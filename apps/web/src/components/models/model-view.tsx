"use client";

// Model result: selection and held-out evaluation first, then diagnostics, explainability,
// split manifest, model card exports and scoring of new data (progressive disclosure).
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { ActualVsPredicted, ForecastChart, ImportanceBars, RocCurve } from "@/components/models/model-charts";
import { Button, ErrorNotice, Notices, Panel, ScrollArea, StateBadge, Tag } from "@/components/ui";
import { type CandidateResult, type Dataset, type Job, type MetricValue, type ModelVersionOut, TERMINAL_JOB_STATES, apiPost } from "@/lib/api/client";
import { useJob, useModelPredictions } from "@/lib/api/hooks";
import { UNDEFINED_MARK, cellText, formatDateTime, formatNumber, shortDigest } from "@/lib/format";

const FINDING: Record<string, { label: string; tone: "neutral" | "accent" | "warn" }> = {
  no_evidence_against: { label: "passed", tone: "neutral" },
  evidence_against: { label: "evidence against", tone: "warn" },
  violated: { label: "violated", tone: "warn" },
  not_assessed: { label: "informational", tone: "neutral" },
};

function metricText(m: MetricValue | undefined): string {
  if (!m) return UNDEFINED_MARK;
  if (m.value === null || m.value === undefined) return `undefined${m.undefined_reason ? ` (${m.undefined_reason})` : ""}`;
  let s = formatNumber(m.value, 4);
  if (m.ci_low != null && m.ci_high != null) s += ` [${formatNumber(m.ci_low, 3)}, ${formatNumber(m.ci_high, 3)}]`;
  if (m.sd != null) s += ` ± ${formatNumber(m.sd, 3)}`;
  return s;
}

function Table({ name, columns, rows, note }: { name: string; columns: string[]; rows: unknown[][]; note?: string | null }) {
  return (
    <div className="space-y-1">
      <ScrollArea label={`${name}, scrollable`} className="max-h-80 overflow-auto rounded border border-line">
        <table className="w-full border-collapse text-[12px]" aria-label={name}>
          <thead className="sticky top-0 bg-surface-2">
            <tr>
              {columns.map((c) => (
                <th key={c} scope="col" className="border-b border-line px-2 py-1 text-left font-semibold text-ink-2">
                  {c}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.slice(0, 200).map((r, i) => (
              <tr key={i} className="odd:bg-surface even:bg-surface-2/40">
                {r.map((v, j) => (
                  <td key={j} className="whitespace-nowrap border-b border-line px-2 py-0.5 tabular-nums text-ink">
                    {typeof v === "number" ? formatNumber(v, 5) : cellText(v)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </ScrollArea>
      {note && <p className="text-[11px] text-ink-3">{note}</p>}
    </div>
  );
}

function Candidates({ cands, task, primary }: { cands: CandidateResult[]; task: string; primary: string | null | undefined }) {
  const names = Array.from(new Set(cands.flatMap((c) => (c.test ?? []).map((m) => m.name))));
  const heldOut = task === "forecast" ? "backtest" : task === "clustering" ? "" : "test";
  return (
    <ScrollArea label="Candidate models, scrollable" className="overflow-auto rounded border border-line">
      <table className="w-full border-collapse text-[12px]" aria-label="Candidate models">
        <thead className="bg-surface-2">
          <tr>
            <th scope="col" className="border-b border-line px-2 py-1 text-left">model</th>
            {names.map((n) => (
              <th key={n} scope="col" className="border-b border-line px-2 py-1 text-left">
                {n}
                {n === primary ? " ★" : ""} {heldOut && <span className="font-normal text-ink-3">({heldOut})</span>}
              </th>
            ))}
            {task !== "forecast" && task !== "clustering" && (
              <th scope="col" className="border-b border-line px-2 py-1 text-left">
                {primary} <span className="font-normal text-ink-3">(training CV, mean ± SD)</span>
              </th>
            )}
          </tr>
        </thead>
        <tbody>
          {cands.map((c) => (
            <tr key={c.model_id} className={c.selected ? "bg-accent-soft/40" : ""}>
              <th scope="row" className="border-b border-line px-2 py-1 text-left font-medium">
                {c.title} {c.selected && <Tag tone="accent">selected</Tag>} {c.is_baseline && <Tag>baseline</Tag>}
              </th>
              {c.failed_reason ? (
                <td colSpan={names.length + 1} className="border-b border-line px-2 py-1 text-danger">
                  failed: {c.failed_reason}
                </td>
              ) : (
                <>
                  {names.map((n) => (
                    <td key={n} className="border-b border-line px-2 py-1 tabular-nums">
                      {metricText((c.test ?? []).find((m) => m.name === n))}
                    </td>
                  ))}
                  {task !== "forecast" && task !== "clustering" && (
                    <td className="border-b border-line px-2 py-1 tabular-nums">{metricText((c.cv ?? []).find((m) => m.name === primary))}</td>
                  )}
                </>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </ScrollArea>
  );
}

function PredictPanel({ model, datasets }: { model: ModelVersionOut; datasets: Dataset[] }) {
  const qc = useQueryClient();
  const [datasetId, setDatasetId] = useState("");
  const [keep, setKeep] = useState<string[]>([]);
  const [jobId, setJobId] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const job = useJob(jobId);
  const preds = useModelPredictions(model.id);
  const ds = datasets.find((d) => d.id === datasetId);
  const cols = ds?.latest_version?.dataset_schema.columns.map((c) => c.name) ?? [];
  const features = (model.feature_schema ?? []).map((f) => String(f.column));
  const missing = ds ? features.filter((f) => !cols.includes(f)) : [];
  const done = job.data && TERMINAL_JOB_STATES.has(job.data.state);
  const succeeded = job.data?.state === "succeeded";
  useEffect(() => {
    if (succeeded) void qc.invalidateQueries({ queryKey: ["model-predictions", model.id] });
  }, [succeeded, qc, model.id]);

  const run = async () => {
    if (!ds?.latest_version) return;
    setError(null);
    try {
      const j = await apiPost<Job>(`/models/${model.id}/predictions`, { dataset_version_id: ds.latest_version.id, keep_columns: keep });
      setJobId(j.id);
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Panel title="Score a dataset">
      <div className="space-y-3 text-[13px]">
        <p className="text-ink-2">
          Required features: <span className="font-mono text-[12px]">{features.join(", ")}</span>. Missing features are refused; unseen categories and missing values are counted and reported.
        </p>
        <label className="block">
          <span className="text-[12px] text-ink-2">Dataset (latest version)</span>
          <select aria-label="Dataset to score" className="mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2" value={datasetId} onChange={(e) => (setDatasetId(e.target.value), setKeep([]))}>
            <option value="">Choose…</option>
            {datasets.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name}
              </option>
            ))}
          </select>
        </label>
        {missing.length > 0 && <p className="text-danger">This dataset lacks: {missing.join(", ")}.</p>}
        {ds && (
          <fieldset>
            <legend className="text-[12px] text-ink-2">Pass-through columns (e.g. an identifier)</legend>
            <div className="mt-1 flex flex-wrap gap-2">
              {cols.slice(0, 40).map((c) => (
                <label key={c} className="flex items-center gap-1 text-[12px]">
                  <input type="checkbox" checked={keep.includes(c)} onChange={(e) => setKeep(e.target.checked ? [...keep, c] : keep.filter((k) => k !== c))} />
                  {c}
                </label>
              ))}
            </div>
          </fieldset>
        )}
        <div className="flex items-center gap-2">
          <Button variant="primary" disabled={!ds || missing.length > 0 || Boolean(jobId && !done)} onClick={run}>
            Score
          </Button>
          {job.data && <StateBadge state={job.data.state} />}
          {job.data?.state === "failed" && <span className="text-danger">{job.data.error_message}</span>}
        </div>
        {error != null && <ErrorNotice error={error} />}
        {(preds.data?.items.length ?? 0) > 0 && (
          <Table
            name="Prediction runs"
            columns={["created", "rows", "unknown categories", "output dataset version"]}
            rows={(preds.data?.items ?? []).map((p) => [
              formatDateTime(p.created_at),
              p.n_rows,
              Object.entries((p.report.unknown_categories ?? {}) as Record<string, number>)
                .filter(([, v]) => v > 0)
                .map(([k, v]) => `${k}: ${v}`)
                .join(", ") || "none",
              p.output_dataset_version_id.slice(0, 8),
            ])}
            note="Each run creates a new immutable version of the model's prediction dataset (see Datasets)."
          />
        )}
      </div>
    </Panel>
  );
}

export function ModelView({ model, datasets }: { model: ModelVersionOut; datasets: Dataset[] }) {
  const env = model.envelope;
  const r = env.result;
  const tables = Object.fromEntries((r.tables ?? []).map((t) => [t.name, t]));
  const charts = r.charts as Record<string, Record<string, unknown>>;
  const exp = (format: string) => `/api/axiom/models/${model.id}/export?format=${format}`;
  return (
    <div className="space-y-4">
      <Panel
        title={model.name}
        actions={
          <>
            <a className="text-[12px] text-accent hover:underline" href={exp("model_card")} download>
              Model card (.md)
            </a>
            <a className="text-[12px] text-accent hover:underline" href={exp("html")} download>
              Report (.html)
            </a>
            <a className="text-[12px] text-accent hover:underline" href={exp("json")} download>
              JSON
            </a>
          </>
        }
      >
        <div className="space-y-2 text-[13px]">
          <p className="flex flex-wrap items-center gap-2">
            <Tag>{r.task}</Tag>
            {r.target && <span>target <strong>{r.target}</strong></span>}
            <Tag tone={env.status === "succeeded" ? "neutral" : "warn"}>{env.status.replace("_", " ")}</Tag>
            <span className="text-ink-3">selected by: {r.selection_rule}</span>
          </p>
          {(r.interpretation ?? []).map((s, i) => (
            <p key={i} className="text-ink-2">
              {s}
            </p>
          ))}
          <Notices items={env.warnings ?? []} />
        </div>
      </Panel>

      <Panel title={r.task === "forecast" ? "Candidates — rolling-origin backtest (held-out)" : r.task === "clustering" ? "Candidates" : "Candidates — held-out test rows (never used for selection)"}>
        <Candidates cands={r.candidates ?? []} task={r.task} primary={r.primary_metric} />
        <p className="mt-1 text-[11px] text-ink-3">
          ★ primary metric.{" "}
          {r.task === "forecast"
            ? "Errors pooled over every backtest origin and step; interval coverage is the share of held-out values inside the prediction interval."
            : r.task === "clustering"
              ? "Internal metrics only: there is no ground truth."
              : "Brackets: 95% bootstrap interval over test rows (sampling variability of the test set only)."}
        </p>
      </Panel>

      {r.task === "forecast" && charts.forecast && (
        <Panel title="Forecast">
          <ForecastChart charts={charts} />
        </Panel>
      )}
      <div className="grid gap-4 lg:grid-cols-2">
        {charts.actual_vs_predicted && (
          <Panel title="Actual vs predicted (held-out)">
            <ActualVsPredicted data={charts.actual_vs_predicted} />
          </Panel>
        )}
        {charts.roc_curve && (
          <Panel title="ROC curve (held-out)">
            <RocCurve data={charts.roc_curve} />
          </Panel>
        )}
        {tables.permutation_importance && (
          <Panel title="Permutation importance (held-out)">
            <ImportanceBars rows={tables.permutation_importance.rows} />
            <p className="text-[11px] text-ink-3">{tables.permutation_importance.note}</p>
          </Panel>
        )}
      </div>

      <Panel title="Checks">
        <ul className="space-y-1 text-[13px]">
          {(r.checks ?? []).map((c) => (
            <li key={c.assumption_id} className="flex flex-wrap items-baseline gap-2">
              <Tag tone={FINDING[c.finding]?.tone ?? "neutral"}>{FINDING[c.finding]?.label ?? c.finding}</Tag>
              <span className="font-medium">{c.assumption_id.replaceAll("_", " ")}</span>
              <span className="text-ink-2">{c.note}</span>
            </li>
          ))}
        </ul>
        {((r.excluded_features ?? []).length > 0 || (r.leakage_flags ?? []).length > 0) && (
          <ul className="mt-2 space-y-1 text-[12px]">
            {(r.excluded_features ?? []).map((e) => (
              <li key={e.column}>
                <Tag>excluded</Tag> <strong>{e.column}</strong>: {e.reason}
              </li>
            ))}
            {(r.leakage_flags ?? []).map((f) => (
              <li key={f.column}>
                <Tag tone="warn">possible leakage</Tag> <strong>{f.column}</strong>: {f.note}
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <details className="rounded-lg border border-line bg-surface p-4">
        <summary className="cursor-pointer text-[13px] font-semibold">Tables, split manifest and preprocessing</summary>
        <div className="mt-3 space-y-4">
          {(r.tables ?? [])
            .filter((t) => t.name !== "permutation_importance")
            .map((t) => (
              <div key={t.name}>
                <h3 className="mb-1 text-[12px] font-semibold">{t.name.replaceAll("_", " ")}</h3>
                <Table name={t.name} columns={t.columns} rows={t.rows} note={t.note} />
              </div>
            ))}
          {r.split && (
            <div>
              <h3 className="mb-1 text-[12px] font-semibold">split manifest</h3>
              <Table name="split manifest" columns={["field", "value"]} rows={Object.entries(r.split).map(([k, v]) => [k, typeof v === "object" && v !== null ? JSON.stringify(v) : v])} />
            </div>
          )}
          <ul className="list-disc pl-5 text-[12px] text-ink-2">
            {(r.preprocessing ?? []).map((p, i) => (
              <li key={i}>{p}</li>
            ))}
          </ul>
          <p className="text-[11px] text-ink-3">
            Input {shortDigest(env.inputs[0]?.artifact_digest ?? "")} · environment {shortDigest(env.provenance.environment_hash)} · seed {env.provenance.seed ?? UNDEFINED_MARK} · {env.method.library_version}
          </p>
          <div>
            <h3 className="mb-1 text-[12px] font-semibold">limitations</h3>
            <ul className="list-disc pl-5 text-[12px] text-ink-2">
              {(r.model_card.limitations ?? []).map((l, i) => (
                <li key={i}>{l}</li>
              ))}
            </ul>
          </div>
        </div>
      </details>

      {model.can_score ? <PredictPanel model={model} datasets={datasets} /> : <p className="text-[12px] text-ink-3">Forecast models issue forecasts (above); they do not score rows.</p>}
    </div>
  );
}
