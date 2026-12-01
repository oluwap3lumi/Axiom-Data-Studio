"use client";

import { useState } from "react";

import { BoxSummary, CorrelationHeatmap, Histogram, ScatterPlot, TopValues } from "@/components/charts";
import { ErrorNotice, Loading, Notices, Panel, Stat, Tag } from "@/components/ui";
import type { ColumnProfile, ProfileReport } from "@/lib/api/client";
import { useScatter } from "@/lib/api/hooks";
import { UNDEFINED_MARK, cellText, formatCount, formatDateTime, formatNumber, formatRate, shortDigest } from "@/lib/format";

function Undefined({ reason }: { reason?: string }) {
  return (
    <span className="text-ink-3" title={reason}>
      {UNDEFINED_MARK}
      {reason && <span className="sr-only"> undefined: {reason}</span>}
    </span>
  );
}

function NumericDetail({ c }: { c: ColumnProfile }) {
  const n = c.numeric;
  if (!n) return null;
  const rows: [string, number | string | boolean | null | undefined, string?][] = [
    ["Finite values", n.finite_count],
    ["Min", n.min, "min"],
    ["Max", n.max, "max"],
    ["Mean", n.mean, "mean"],
    ["Std. deviation (sample, n−1)", n.std, "std"],
    ["Variance (sample)", n.variance, "variance"],
    ...n.quantiles.map((q): [string, number | null | undefined, string] => [`Quantile p${Math.round(q.p * 100)}`, q.value, "quantiles"]),
    ["Zeros", n.zero_count],
    ["Negative values", n.negative_count],
    ["NaN", n.nan_count],
    ["+Infinity", n.pos_inf_count],
    ["−Infinity", n.neg_inf_count],
  ];
  return (
    <table className="data-table" aria-label={`Numeric summary of ${c.name}`}>
      <tbody>
        {rows.map(([label, value, key]) => (
          <tr key={label}>
            <th scope="row" className="!static !bg-transparent !font-normal">
              {label}
            </th>
            <td className="num r">
              {value === null || value === undefined ? (
                <Undefined reason={key ? n.undefined?.[key] : undefined} />
              ) : typeof value === "boolean" ? (
                String(value)
              ) : (
                formatNumber(value)
              )}
              {c.unit && value !== null && value !== undefined && typeof value !== "boolean" && label !== "Finite values" && !/Zeros|Negative|NaN|Infinity/.test(label) && (
                <span className="ml-1 text-[11px] text-ink-3">{key === "variance" ? `${c.unit}²` : c.unit}</span>
              )}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function ColumnDetail({ c }: { c: ColumnProfile }) {
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-[15px] font-semibold text-ink">{c.name}</h3>
        <Tag tone="accent">{c.logical_type}</Tag>
        {c.unit && <Tag>unit: {c.unit}</Tag>}
      </div>
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Stat label="Non-null" value={formatCount(c.non_null_count)} />
        <Stat label="Null" value={formatCount(c.null_count)} hint={formatRate(c.null_rate ?? null)} />
        <Stat label="Distinct (non-null)" value={formatCount(c.distinct_count)} />
        {c.boolean && <Stat label="True / False" value={`${formatCount(c.boolean.true_count)} / ${formatCount(c.boolean.false_count)}`} />}
        {c.temporal && <Stat label="Range" value={`${c.temporal.min ?? UNDEFINED_MARK} → ${c.temporal.max ?? UNDEFINED_MARK}`} />}
        {c.categorical?.empty_string_count != null && (
          <Stat label="Empty / whitespace" value={`${formatCount(c.categorical.empty_string_count)} / ${formatCount(c.categorical.whitespace_only_count ?? 0)}`} hint="distinct from null" />
        )}
      </dl>
      <Notices items={c.warnings ?? []} />
      {c.numeric && (
        <div className="grid gap-4 xl:grid-cols-[1fr_300px]">
          <div className="space-y-3">
            <Histogram column={c} />
            <BoxSummary column={c} />
          </div>
          <NumericDetail c={c} />
        </div>
      )}
      {c.categorical && <TopValues column={c} />}
    </div>
  );
}

function ScatterExplorer({ report }: { report: ProfileReport }) {
  const numeric = report.envelope.result.columns.filter((c) => c.numeric);
  const [x, setX] = useState(numeric[0]?.name ?? "");
  const [y, setY] = useState(numeric[1]?.name ?? "");
  const scatter = useScatter(report.dataset_version_id, x || null, y || null);
  const units = Object.fromEntries(report.envelope.result.columns.map((c) => [c.name, c.unit]));
  if (numeric.length < 2) return null;
  return (
    <Panel title="Scatter">
      <div className="mb-3 flex flex-wrap items-end gap-3 text-[12px] text-ink-2">
        <label>
          X axis
          <select value={x} onChange={(e) => setX(e.target.value)} className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink">
            {numeric.map((c) => (
              <option key={c.name} value={c.name}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Y axis
          <select value={y} onChange={(e) => setY(e.target.value)} className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink">
            {numeric.map((c) => (
              <option key={c.name} value={c.name}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
        {x === y && <span className="text-warn">Choose two different columns.</span>}
      </div>
      {scatter.isPending && x !== y && <Loading label="Loading points…" />}
      {scatter.error && <ErrorNotice error={scatter.error} />}
      {scatter.data && <ScatterPlot data={scatter.data} units={units} />}
    </Panel>
  );
}

export function ProfileView({ report }: { report: ProfileReport }) {
  const env = report.envelope;
  const p = env.result;
  const [selected, setSelected] = useState<string>(p.columns[0]?.name ?? "");
  const column = p.columns.find((c) => c.name === selected);

  return (
    <div className="space-y-5">
      <Panel
        title="Dataset profile"
        actions={
          <span className="flex items-center gap-2">
            <Tag tone={env.population.exact ? "accent" : "warn"}>
              {env.population.exact
                ? "exact · all rows"
                : `sampled · ${formatCount(env.population.n_used ?? 0)} of ${formatCount(env.population.n_total ?? 0)} rows · seed ${env.population.sample_seed}`}
            </Tag>
            <Tag>
              {env.method.id} v{env.method.version} · {env.method.library} {env.method.library_version}
            </Tag>
          </span>
        }
      >
        <dl className="grid grid-cols-2 gap-4 md:grid-cols-5">
          <Stat
            label="Rows"
            value={formatCount(p.row_count)}
            hint={p.profiled_row_count !== p.row_count ? `${formatCount(p.profiled_row_count)} profiled (sample)` : undefined}
          />
          <Stat label="Columns" value={formatCount(p.column_count)} />
          <Stat label="Duplicate rows" value={formatCount(p.duplicate_row_count)} hint="identical to an earlier row (nulls equal)" />
          <Stat label="Computed" value={formatDateTime(report.created_at)} />
          <Stat label="Input digest" value={<span className="font-mono text-[12px]">{shortDigest(env.inputs[0]?.artifact_digest ?? "")}</span>} />
        </dl>
        <div className="mt-3">
          <Notices items={(env.warnings ?? []).filter((w) => !w.column)} />
        </div>
        <ul className="mt-3 list-disc space-y-0.5 pl-5 text-[12px] text-ink-3">
          {(env.limitations ?? []).map((l) => (
            <li key={l}>{l}</li>
          ))}
        </ul>
      </Panel>

      <div className="grid gap-5 xl:grid-cols-[minmax(0,420px)_1fr]">
        <Panel title="Columns" bodyClassName="max-h-[640px] overflow-auto">
          <table className="data-table" aria-label="Column overview">
            <thead>
              <tr>
                <th scope="col">Column</th>
                <th scope="col">Type</th>
                <th scope="col" className="r">
                  Null %
                </th>
                <th scope="col" className="r">
                  Distinct
                </th>
                <th scope="col" className="r">
                  Mean / top
                </th>
              </tr>
            </thead>
            <tbody>
              {p.columns.map((c) => (
                <tr key={c.name} className={c.name === selected ? "[&>td]:!bg-accent-soft" : ""}>
                  <td>
                    <button type="button" className="text-left font-semibold text-accent hover:underline" aria-pressed={c.name === selected} onClick={() => setSelected(c.name)}>
                      {c.name}
                    </button>
                    {(c.warnings?.length ?? 0) > 0 && <span className="ml-1 text-[11px] text-warn">⚑ {c.warnings?.length}</span>}
                  </td>
                  <td className="font-mono text-[11px] text-ink-2">{c.logical_type}</td>
                  <td className="num r">{formatRate(c.null_rate ?? null)}</td>
                  <td className="num r">{formatCount(c.distinct_count)}</td>
                  <td className="num r max-w-[120px] truncate">
                    {c.numeric ? formatNumber(c.numeric.mean ?? null, 4) : c.categorical?.top_values[0] ? cellText(c.categorical.top_values[0].value) : UNDEFINED_MARK}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Panel>
        <Panel title="Column detail">{column ? <ColumnDetail c={column} /> : <p className="text-ink-3">Select a column.</p>}</Panel>
      </div>

      {p.correlation && (
        <Panel title="Correlation (Pearson)">
          <CorrelationHeatmap correlation={p.correlation} />
        </Panel>
      )}
      <ScatterExplorer report={report} />

      <details className="rounded-lg border border-line bg-surface p-3 text-[12px]">
        <summary className="cursor-pointer font-semibold text-ink-2">Provenance</summary>
        <dl className="mt-2 grid gap-1 font-mono text-[11px] text-ink-2 md:grid-cols-2">
          <div>run_id: {env.provenance.run_id}</div>
          <div>environment_hash: {env.provenance.environment_hash}</div>
          {Object.entries(env.provenance.environment).map(([k, v]) => (
            <div key={k}>
              {k}: {v}
            </div>
          ))}
          <div>parameters: {JSON.stringify(env.parameters)}</div>
        </dl>
      </details>
    </div>
  );
}
