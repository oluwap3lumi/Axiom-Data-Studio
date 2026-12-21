"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

import { ResultCharts } from "@/components/lab/stat-charts";
import { Button, ErrorNotice, Panel, ScrollArea, Tag } from "@/components/ui";
import { type AnalysisResultOut, type ResultTable, type WorkflowOut, apiPost } from "@/lib/api/client";
import { UNDEFINED_MARK, cellText, formatDateTime, formatNumber, shortDigest } from "@/lib/format";

const MAX_ROWS_SHOWN = 200;
const FINDING: Record<string, { label: string; tone: "neutral" | "accent" | "warn" }> = {
  no_evidence_against: { label: "no evidence against", tone: "neutral" },
  evidence_against: { label: "evidence against", tone: "warn" },
  violated: { label: "violated", tone: "warn" },
  not_assessed: { label: "not assessed", tone: "neutral" },
};

function num(v: number | null | undefined, digits = 4): string {
  return v === null || v === undefined ? UNDEFINED_MARK : formatNumber(v, digits);
}

function pText(p: number | null | undefined): string {
  if (p === null || p === undefined) return UNDEFINED_MARK;
  if (p < 0.0001) return p > 0 && p >= 1e-300 ? p.toExponential(2) : "< 1e-300";
  return p.toFixed(4);
}

function interval(lo: number | null | undefined, hi: number | null | undefined, level: number | null | undefined): string {
  if (lo == null && hi == null) return "";
  const l = level ? `${Math.round(level * 100)}% CI ` : "CI ";
  return `${l}[${lo == null ? "−∞" : formatNumber(lo, 4)}, ${hi == null ? "+∞" : formatNumber(hi, 4)}]`;
}

function DataTable({ table, exportHref }: { table: ResultTable; exportHref: string }) {
  const rows = table.rows.slice(0, MAX_ROWS_SHOWN);
  return (
    <div className="space-y-1">
      <ScrollArea label={`Table ${table.name}, scrollable`} className="max-h-96 overflow-auto rounded border border-line">
        <table className="w-full border-collapse text-[12px]" aria-label={`Table ${table.name}`}>
          <thead className="sticky top-0 bg-surface-2">
            <tr>
              {table.columns.map((c) => (
                <th key={c} scope="col" className="border-b border-line px-2 py-1 text-left font-semibold text-ink-2">
                  {c}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} className="odd:bg-surface even:bg-surface-2/40">
                {r.map((v, j) => (
                  <td key={j} className="whitespace-nowrap border-b border-line px-2 py-0.5 tabular-nums text-ink">
                    {typeof v === "number" ? formatNumber(v, 6) : cellText(v)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </ScrollArea>
      <p className="flex flex-wrap gap-x-3 text-[11px] text-ink-3">
        {table.note && <span>{table.note}</span>}
        {(table.truncated || table.rows.length > MAX_ROWS_SHOWN) && <span>Showing {rows.length} rows{table.truncated ? " (result truncated by the method; counts are exact)" : ""}.</span>}
        <a className="text-accent hover:underline" href={exportHref} download>
          Download CSV
        </a>
      </p>
    </div>
  );
}

export function ResultView({ result, projectId }: { result: AnalysisResultOut; projectId: string }) {
  const router = useRouter();
  const env = result.envelope;
  const raw = env.result;
  // Generated types mark fields with server defaults as optional; normalise once here.
  const r = {
    ...raw,
    tests: raw.tests ?? [],
    estimates: raw.estimates ?? [],
    effect_sizes: raw.effect_sizes ?? [],
    tables: raw.tables ?? [],
    assumption_checks: raw.assumption_checks ?? [],
    interpretation: raw.interpretation ?? [],
    charts: raw.charts ?? {},
    sample: { ...raw.sample, exclusions: raw.sample.exclusions ?? [] },
  };
  const assumptions = [...(env.assumptions ?? []), ...(env.limitations ?? [])];
  const base = `/api/axiom/analysis-results/${result.id}/export`;
  const [wfError, setWfError] = useState<unknown>(null);
  const [creating, setCreating] = useState(false);
  const warn = env.status === "assumption_warning" || env.status === "not_identified";

  const toWorkflow = async () => {
    setCreating(true);
    setWfError(null);
    try {
      const wf = await apiPost<WorkflowOut>(`/analysis-results/${result.id}/workflow`, { name: `${result.title} (${result.id.slice(0, 6)})`.slice(0, 120) });
      router.push(`/projects/${projectId}/workflows/${wf.id}`);
    } catch (e) {
      setWfError(e);
      setCreating(false);
    }
  };

  return (
    <div className="space-y-4">
      <Panel
        title={result.title}
        actions={
          <>
            <a className="text-[12px] text-accent hover:underline" href={`${base}?format=html`} download>
              HTML report
            </a>
            <a className="text-[12px] text-accent hover:underline" href={`${base}?format=summary_csv`} download>
              Summary CSV
            </a>
            <a className="text-[12px] text-accent hover:underline" href={`${base}?format=json`} download>
              JSON
            </a>
            <Button onClick={toWorkflow} disabled={creating}>
              {creating ? "Creating…" : "Create workflow"}
            </Button>
          </>
        }
      >
        <div className="mb-3 flex flex-wrap items-center gap-2 text-[12px] text-ink-3">
          <Tag tone={warn ? "warn" : "accent"}>{env.status.replace(/_/g, " ")}</Tag>
          <span>
            {env.method.id} v{env.method.version}
          </span>
          <span>·</span>
          <span>
            {r.sample.n_used.toLocaleString()} of {r.sample.n_rows.toLocaleString()} rows used
          </span>
          <span>·</span>
          <span>{formatDateTime(result.created_at)}</span>
        </div>
        {wfError !== null && <ErrorNotice error={wfError} />}
        <div className="space-y-1.5" aria-label="Interpretation">
          {r.interpretation.map((s, i) => (
            <p key={i} className="text-[13px] leading-relaxed text-ink">
              {s}
            </p>
          ))}
        </div>
        {r.hypotheses && (
          <p className="mt-2 text-[12px] text-ink-2">
            H0: {r.hypotheses.null} · H1: {r.hypotheses.alternative} ({r.hypotheses.tail}) · α = {r.alpha}
          </p>
        )}
      </Panel>

      {(r.tests.length > 0 || r.estimates.length > 0 || r.effect_sizes.length > 0) && (
        <Panel title="Key results">
          <div className="grid gap-4 lg:grid-cols-3">
            {r.tests.length > 0 && (
              <section aria-label="Tests">
                <h3 className="mb-1 text-[12px] font-semibold text-ink-2">Tests</h3>
                <ul className="space-y-1.5 text-[13px]">
                  {r.tests.map((t, i) => (
                    <li key={i}>
                      <span className="font-medium">{t.name}</span> = {num(t.statistic)}
                      {t.df != null && <span className="text-ink-2"> (df {num(t.df, 5)}{t.df2 != null ? `, ${num(t.df2, 5)}` : ""})</span>}
                      <br />
                      <span className="text-ink-2">p = {pText(t.p_value)}{t.p_adjusted != null ? ` · adjusted ${pText(t.p_adjusted)}` : ""}{t.exact ? " (exact)" : ""}</span>
                      {t.undefined_reason && <span className="block text-[12px] text-warn">Undefined: {t.undefined_reason}</span>}
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {r.estimates.length > 0 && (
              <section aria-label="Estimates">
                <h3 className="mb-1 text-[12px] font-semibold text-ink-2">Estimates</h3>
                <ul className="space-y-1.5 text-[13px]">
                  {r.estimates.slice(0, 12).map((e, i) => (
                    <li key={i}>
                      <span className="font-medium">{e.name}</span> = {num(e.value)}
                      {e.unit ? ` ${e.unit}` : ""}
                      {(e.ci_low != null || e.ci_high != null) && <span className="block text-[12px] text-ink-2">{interval(e.ci_low, e.ci_high, e.ci_level)}{e.ci_method ? ` · ${e.ci_method}` : ""}</span>}
                      {e.undefined_reason && <span className="block text-[12px] text-warn">Undefined: {e.undefined_reason}</span>}
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {r.effect_sizes.length > 0 && (
              <section aria-label="Effect sizes">
                <h3 className="mb-1 text-[12px] font-semibold text-ink-2">Effect sizes</h3>
                <ul className="space-y-1.5 text-[13px]">
                  {r.effect_sizes.map((e, i) => (
                    <li key={i}>
                      <span className="font-medium">{e.name}</span> = {num(e.value)}
                      {(e.ci_low != null || e.ci_high != null) && <span className="block text-[12px] text-ink-2">{interval(e.ci_low, e.ci_high, e.ci_level)}</span>}
                      <span className="block text-[11px] text-ink-3">{e.definition}</span>
                      {e.undefined_reason && <span className="block text-[12px] text-warn">Undefined: {e.undefined_reason}</span>}
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </div>
        </Panel>
      )}

      {r.assumption_checks.length > 0 && (
        <Panel title="Assumption checks">
          <p className="mb-2 text-[11px] text-ink-3">Checks report evidence; they never prove an assumption holds.</p>
          <ul className="space-y-2">
            {r.assumption_checks.map((c, i) => {
              const f = FINDING[c.finding] ?? { label: c.finding, tone: "neutral" as const };
              return (
                <li key={i} className="text-[13px]">
                  <Tag tone={f.tone}>{f.label}</Tag> <span className="font-medium">{c.method}</span>
                  {c.p_value != null && <span className="text-ink-2"> · p = {pText(c.p_value)}</span>}
                  <span className="block text-[12px] text-ink-2">{c.note}</span>
                </li>
              );
            })}
          </ul>
        </Panel>
      )}

      {Object.keys(r.charts).length > 0 && (
        <Panel title="Charts">
          <ResultCharts charts={r.charts as Record<string, unknown>} />
        </Panel>
      )}

      {r.tables.length > 0 && (
        <Panel title="Tables">
          <div className="space-y-2">
            {r.tables.map((t, i) => (
              <details key={t.name} open={i === 0} className="rounded border border-line p-2">
                <summary className="cursor-pointer text-[12px] font-semibold text-ink-2">
                  {t.name} <span className="font-normal text-ink-3">({t.rows.length} rows)</span>
                </summary>
                <div className="mt-2">
                  <DataTable table={t} exportHref={`${base}?format=table_csv&table=${encodeURIComponent(t.name)}`} />
                </div>
              </details>
            ))}
          </div>
        </Panel>
      )}

      <Panel title="Data, method and provenance">
        <details className="mb-2">
          <summary className="cursor-pointer text-[12px] font-semibold text-ink-2">Data used</summary>
          <p className="mt-1 text-[12px] text-ink-2">{r.sample.missing_policy}</p>
          {r.sample.exclusions.length ? (
            <ul className="mt-1 list-disc pl-5 text-[12px]">
              {r.sample.exclusions.map((e, i) => (
                <li key={i}>
                  {e.reason}: {e.count.toLocaleString()} rows
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-1 text-[12px] text-ink-3">No rows excluded.</p>
          )}
        </details>
        <details className="mb-2">
          <summary className="cursor-pointer text-[12px] font-semibold text-ink-2">Assumptions and limitations</summary>
          <ul className="mt-1 list-disc pl-5 text-[12px] text-ink-2">
            {assumptions.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
        </details>
        <details>
          <summary className="cursor-pointer text-[12px] font-semibold text-ink-2">Provenance and parameters</summary>
          <dl className="mt-1 grid grid-cols-[160px_1fr] gap-x-3 gap-y-0.5 text-[12px]">
            <dt className="text-ink-3">Input snapshot</dt>
            <dd className="font-mono">{env.inputs[0] ? shortDigest(env.inputs[0].artifact_digest) : UNDEFINED_MARK}</dd>
            <dt className="text-ink-3">Libraries</dt>
            <dd>{env.method.library_version}</dd>
            <dt className="text-ink-3">Environment</dt>
            <dd className="font-mono">{shortDigest(env.provenance.environment_hash)}</dd>
            <dt className="text-ink-3">Seed</dt>
            <dd>{env.provenance.seed ?? UNDEFINED_MARK}</dd>
            <dt className="text-ink-3">Run</dt>
            <dd className="font-mono">{env.provenance.run_id ?? UNDEFINED_MARK}</dd>
          </dl>
          <ScrollArea as="pre" label="Parameters" className="mt-2 max-h-64 overflow-auto rounded bg-surface-2 p-2 text-[11px]">{JSON.stringify(env.parameters, null, 2)}</ScrollArea>
        </details>
      </Panel>
    </div>
  );
}
