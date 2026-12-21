"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { Button, EmptyState, ErrorNotice, Loading, Panel, ScrollArea, StateBadge, Tag } from "@/components/ui";
import { ApiError, type DatasetVersion, type Job, type QualityRule, type RuleResult, apiPost, downloadUrl } from "@/lib/api/client";
import { keys, useJob, useQuality } from "@/lib/api/hooks";
import { UNDEFINED_MARK, cellText, formatCount, formatDateTime, formatRate } from "@/lib/format";

type Kind = QualityRule["kind"];
const KINDS: { id: Kind; label: string }[] = [
  { id: "not_null", label: "Not null" },
  { id: "unique", label: "Unique" },
  { id: "range", label: "Range" },
  { id: "allowed_values", label: "Allowed values" },
];
const NUMERIC_OR_TEMPORAL = new Set(["integer", "float", "decimal", "date", "timestamp", "timestamp_tz"]);
const ALLOWED_TYPES = new Set(["string", "integer", "boolean"]);

const STATUS_STYLE: Record<string, string> = {
  passed: "bg-ok-soft text-ok",
  failed: "bg-danger-soft text-danger",
  not_evaluated: "bg-surface-2 text-ink-3",
};

function StatusPill({ status }: { status: string }) {
  const label = status === "not_evaluated" ? "not evaluated" : status;
  const icon = status === "passed" ? "✓" : status === "failed" ? "✕" : "–";
  return (
    <span className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold uppercase ${STATUS_STYLE[status] ?? ""}`}>
      <span aria-hidden>{icon}</span>
      {label}
    </span>
  );
}

function RuleBuilder({ v, onAdd, existing }: { v: DatasetVersion; onAdd: (r: QualityRule) => void; existing: string[] }) {
  const columns = v.dataset_schema.columns;
  const [kind, setKind] = useState<Kind>("not_null");
  const [column, setColumn] = useState(columns[0]?.name ?? "");
  const [keyCols, setKeyCols] = useState<string[]>([]);
  const [min, setMin] = useState("");
  const [max, setMax] = useState("");
  const [inclusive, setInclusive] = useState(true);
  const [allowed, setAllowed] = useState("");
  const [threshold, setThreshold] = useState("0");
  const [error, setError] = useState<string | null>(null);

  const eligible = columns.filter((c) =>
    kind === "range" ? NUMERIC_OR_TEMPORAL.has(c.logical_type) : kind === "allowed_values" ? ALLOWED_TYPES.has(c.logical_type) : true,
  );
  const col = columns.find((c) => c.name === column);
  const temporal = col && ["date", "timestamp", "timestamp_tz"].includes(col.logical_type);

  const add = () => {
    setError(null);
    const rate = Number(threshold) / 100;
    if (!(rate >= 0 && rate <= 1)) return setError("Allowed failure rate must be between 0 and 100%.");
    const cols = kind === "unique" ? keyCols : [column];
    if (!cols.length || cols.some((c) => !c)) return setError("Choose the column(s) for this rule.");
    const parse = (s: string): number | string | null => (s.trim() === "" ? null : temporal ? s.trim() : Number(s));
    const rule: QualityRule = {
      id: `${kind}_${cols.join("_")}`.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 56),
      kind,
      columns: cols,
      inclusive: true,
      max_failure_rate: rate,
    };
    if (kind === "range") {
      const lo = parse(min);
      const hi = parse(max);
      if (lo === null && hi === null) return setError("Range rules need a minimum and/or maximum.");
      if ((typeof lo === "number" && Number.isNaN(lo)) || (typeof hi === "number" && Number.isNaN(hi))) return setError("Bounds must be numbers.");
      Object.assign(rule, { min: lo, max: hi, inclusive });
    }
    if (kind === "allowed_values") {
      const values = allowed.split("\n").map((s) => s.trim()).filter(Boolean);
      if (!values.length) return setError("List at least one allowed value (one per line).");
      rule.allowed = values;
    }
    let id = rule.id;
    for (let n = 2; existing.includes(id); n++) id = `${rule.id}_${n}`;
    onAdd({ ...rule, id });
  };

  return (
    <fieldset className="space-y-3 rounded-md border border-line p-3">
      <legend className="px-1 text-[12px] font-semibold text-ink-2">Add a rule</legend>
      <div className="flex flex-wrap items-end gap-3 text-[12px] text-ink-2">
        <label>
          Rule
          <select aria-label="Rule kind" value={kind} onChange={(e) => setKind(e.target.value as Kind)} className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink">
            {KINDS.map((k) => (
              <option key={k.id} value={k.id}>
                {k.label}
              </option>
            ))}
          </select>
        </label>
        {kind !== "unique" ? (
          <label>
            Column
            <select aria-label="Rule column" value={column} onChange={(e) => setColumn(e.target.value)} className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink">
              <option value="">Choose…</option>
              {eligible.map((c) => (
                <option key={c.name} value={c.name}>
                  {c.name} ({c.logical_type})
                </option>
              ))}
            </select>
          </label>
        ) : (
          <fieldset className="max-w-xl">
            <legend>Key column(s)</legend>
            <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1">
              {columns.map((c) => (
                <label key={c.name} className="inline-flex items-center gap-1 text-ink">
                  <input
                    type="checkbox"
                    checked={keyCols.includes(c.name)}
                    onChange={(e) => setKeyCols((prev) => (e.target.checked ? [...prev, c.name] : prev.filter((x) => x !== c.name)))}
                  />
                  {c.name}
                </label>
              ))}
            </div>
          </fieldset>
        )}
        {kind === "range" && (
          <>
            <label>
              Minimum
              <input value={min} onChange={(e) => setMin(e.target.value)} placeholder={temporal ? "YYYY-MM-DD" : "none"} className="mt-1 block h-8 w-32 rounded-md border border-line-strong bg-surface px-2 text-ink" />
            </label>
            <label>
              Maximum
              <input value={max} onChange={(e) => setMax(e.target.value)} placeholder={temporal ? "YYYY-MM-DD" : "none"} className="mt-1 block h-8 w-32 rounded-md border border-line-strong bg-surface px-2 text-ink" />
            </label>
            <label className="flex h-8 items-center gap-1.5">
              <input type="checkbox" checked={inclusive} onChange={(e) => setInclusive(e.target.checked)} />
              Inclusive bounds
            </label>
          </>
        )}
        {kind === "allowed_values" && (
          <label>
            Allowed values (one per line, exact match)
            <textarea value={allowed} onChange={(e) => setAllowed(e.target.value)} rows={3} className="mt-1 block w-56 rounded-md border border-line-strong bg-surface px-2 py-1 text-ink" />
          </label>
        )}
        <label>
          Allowed failure rate (%)
          <input type="number" min={0} max={100} step="0.1" value={threshold} onChange={(e) => setThreshold(e.target.value)} className="mt-1 block h-8 w-24 rounded-md border border-line-strong bg-surface px-2 text-ink" />
        </label>
        <Button onClick={add}>Add rule</Button>
      </div>
      {error && <p role="alert" className="text-[12px] text-danger">{error}</p>}
    </fieldset>
  );
}

function describe(r: QualityRule): string {
  const cols = r.columns.join(", ");
  if (r.kind === "range") return `${cols} in ${r.inclusive === false ? "(" : "["}${r.min ?? "−∞"}, ${r.max ?? "+∞"}${r.inclusive === false ? ")" : "]"}`;
  if (r.kind === "allowed_values") return `${cols} ∈ {${(r.allowed ?? []).slice(0, 4).join(", ")}${(r.allowed ?? []).length > 4 ? ", …" : ""}}`;
  return `${r.kind === "unique" ? "unique" : "not null"}: ${cols}`;
}

function ResultRow({ r }: { r: RuleResult }) {
  return (
    <tr>
      <td>
        <StatusPill status={r.status} />
      </td>
      <td>
        <div className="font-semibold">{r.description}</div>
        <div className="font-mono text-[11px] text-ink-3">
          {r.rule_id} · {r.kind}
        </div>
        {r.note && <div className="mt-0.5 text-[11px] text-ink-3">{r.note}</div>}
      </td>
      <td className="num r">{formatCount(r.n_evaluated)}</td>
      <td className="num r">{formatCount(r.n_excluded ?? 0)}</td>
      <td className={`num r ${r.n_failed > 0 ? "font-semibold text-danger" : ""}`}>{formatCount(r.n_failed)}</td>
      <td className="num r" title={r.undefined_reason ?? undefined}>
        {r.failure_rate == null ? UNDEFINED_MARK : formatRate(r.failure_rate, 2)}
      </td>
      <td className="num r">≤ {formatRate(r.max_failure_rate, 1)}</td>
      <td>
        {Object.entries(r.details ?? {}).map(([k, val]) => (
          <div key={k} className="text-[11px] text-ink-2">
            {k.replace(/_/g, " ")}: <span className="num">{formatCount(val)}</span>
          </div>
        ))}
        {(r.evidence ?? []).length > 0 && (
          <details className="text-[12px]">
            <summary className="cursor-pointer text-accent">
              Evidence ({r.evidence?.length}
              {r.evidence_truncated ? ` of ${formatCount(r.n_failed)}` : ""})
            </summary>
            <table className="data-table mt-1 text-[11px]" aria-label={`Evidence for ${r.rule_id}`}>
              <thead>
                <tr>
                  <th scope="col" className="r">
                    Row
                  </th>
                  {Object.keys(r.evidence?.[0]?.values ?? {}).map((k) => (
                    <th key={k} scope="col">
                      {k}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {r.evidence?.map((e, i) => (
                  <tr key={i}>
                    <td className="num r">{e.row_number ?? "—"}</td>
                    {Object.values(e.values).map((val, j) => (
                      <td key={j}>{val === null ? <span className="null-cell">null</span> : cellText(val)}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
        )}
      </td>
    </tr>
  );
}

export function QualityPanel({ v }: { v: DatasetVersion }) {
  const qc = useQueryClient();
  const report = useQuality(v.id);
  const [rules, setRules] = useState<QualityRule[]>([]);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<unknown>(null);
  const polled = useJob(job?.id ?? null);
  const state = polled.data?.state;
  const finishedId = state === "succeeded" ? polled.data?.id : null;
  useEffect(() => {
    if (finishedId) void qc.invalidateQueries({ queryKey: keys.quality(v.id) });
  }, [finishedId, qc, v.id]);

  // Start from the last run's rules so checks are easy to repeat.
  const lastRules = useMemo(() => (report.data?.envelope.parameters?.rules as QualityRule[] | undefined) ?? [], [report.data]);
  const [seeded, setSeeded] = useState(false);
  if (!seeded && lastRules.length && rules.length === 0) {
    setSeeded(true);
    setRules(lastRules);
  }

  const run = async () => {
    setError(null);
    try {
      setJob(await apiPost<Job>(`/dataset-versions/${v.id}/quality-runs`, { rules }));
    } catch (e) {
      setError(e);
    }
  };
  const notFound = report.error instanceof ApiError && report.error.code === "quality_not_found";
  const res = report.data?.envelope.result;

  return (
    <div className="space-y-4">
      <Panel title="Quality rules">
        <div className="space-y-3">
          <RuleBuilder v={v} existing={rules.map((r) => r.id)} onAdd={(r) => setRules((prev) => [...prev, r])} />
          {rules.length > 0 && (
            <ul className="space-y-1" aria-label="Rules to run">
              {rules.map((r) => (
                <li key={r.id} className="flex items-center justify-between gap-2 rounded border border-line px-2 py-1 text-[13px]">
                  <span>
                    {describe(r)} <span className="ml-1 text-[11px] text-ink-3">allowed failures ≤ {formatRate(r.max_failure_rate ?? 0, 1)}</span>
                  </span>
                  <Button variant="ghost" onClick={() => setRules((prev) => prev.filter((x) => x.id !== r.id))} aria-label={`Remove rule ${r.id}`}>
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
          )}
          <div className="flex items-center gap-2">
            <Button variant="primary" onClick={() => void run()} disabled={Boolean(state && !["succeeded", "failed", "cancelled", "interrupted"].includes(state))}>
              Run checks{rules.length ? ` (${rules.length} rule${rules.length > 1 ? "s" : ""})` : ""}
            </Button>
            {polled.data && <StateBadge state={polled.data.state} />}
            {polled.data?.state === "failed" && <span className="text-[12px] text-danger">{polled.data.error_message}</span>}
            <span className="text-[12px] text-ink-3">Import type conformance is always reported.</span>
          </div>
          {error !== null && <ErrorNotice error={error} />}
        </div>
      </Panel>

      {report.isPending && <Loading label="Loading quality report…" />}
      {notFound && <EmptyState title="No quality checks yet">Add rules above and run them against this immutable version.</EmptyState>}
      {report.error && !notFound && <ErrorNotice error={report.error} onRetry={() => report.refetch()} />}
      {report.data && res && (
        <Panel
          title="Quality report"
          bodyClassName=""
          actions={
            <span className="flex items-center gap-2 text-[12px]">
              <Tag>
                {report.data.envelope.method.id} v{report.data.envelope.method.version}
              </Tag>
              <span className="text-ink-3">{formatDateTime(report.data.created_at)}</span>
              <a className="text-accent hover:underline" href={downloadUrl(report.data.artifact.id)} download>
                JSON
              </a>
              <a className="text-accent hover:underline" href={downloadUrl(report.data.csv_artifact.id)} download>
                CSV
              </a>
            </span>
          }
        >
          <p className="px-4 py-2 text-[13px]" aria-live="polite">
            <span className="font-semibold text-ok">{res.passed} passed</span> · <span className="font-semibold text-danger">{res.failed} failed</span> ·{" "}
            <span className="text-ink-3">{res.not_evaluated} not evaluated</span> · {formatCount(res.row_count)} rows. Counts are exact; evidence is capped.
          </p>
          <ScrollArea label="Quality results, scrollable" className="overflow-auto">
            <table className="data-table" aria-label="Quality results">
              <thead>
                <tr>
                  <th scope="col">Status</th>
                  <th scope="col">Rule</th>
                  <th scope="col" className="r">
                    Evaluated
                  </th>
                  <th scope="col" className="r">
                    Excluded
                  </th>
                  <th scope="col" className="r">
                    Failed
                  </th>
                  <th scope="col" className="r">
                    Failure rate
                  </th>
                  <th scope="col" className="r">
                    Threshold
                  </th>
                  <th scope="col">Details &amp; evidence</th>
                </tr>
              </thead>
              <tbody>
                {res.results.map((r) => (
                  <ResultRow key={r.rule_id} r={r} />
                ))}
              </tbody>
            </table>
          </ScrollArea>
        </Panel>
      )}
    </div>
  );
}
