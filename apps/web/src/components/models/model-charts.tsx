"use client";

// Charts for model results. Every chart is drawn from bounded chart data stored in the model
// envelope (never recomputed in the browser); each has a table view in the result tables.
// Multi-series charts carry an HTML legend; identity is never colour alone (line styles differ).
import { useCallback } from "react";

import { EChart, type Tokens, axisCommon, tooltip } from "@/components/charts";
import { formatNumber } from "@/lib/format";

type Rec = Record<string, unknown>;
const nums = (v: unknown): (number | null)[] => (Array.isArray(v) ? v.map((x) => (typeof x === "number" ? x : null)) : []);
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.map((x) => String(x)) : []);
const grid = () => ({ left: 56, right: 16, top: 16, bottom: 40 });

function Legend({ items }: { items: { label: string; swatch: string }[] }) {
  return (
    <ul className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-ink-2" aria-label="Legend">
      {items.map((i) => (
        <li key={i.label} className="flex items-center gap-1.5">
          <span aria-hidden className={`inline-block h-0 w-5 border-t-2 ${i.swatch}`} />
          {i.label}
        </li>
      ))}
    </ul>
  );
}

export function ActualVsPredicted({ data }: { data: Rec }) {
  const build = useCallback(
    (t: Tokens) => {
      const a = nums(data.actual);
      const p = nums(data.predicted);
      const all = [...a, ...p].filter((v): v is number => v !== null);
      const lo = Math.min(...all);
      const hi = Math.max(...all);
      return {
        grid: grid(),
        tooltip: { ...tooltip(t), trigger: "item", formatter: (x: { data: number[] }) => `actual ${formatNumber(x.data[0] ?? null, 4)}<br/>predicted ${formatNumber(x.data[1] ?? null, 4)}` },
        xAxis: { type: "value", name: "actual", nameLocation: "middle", nameGap: 26, scale: true, ...axisCommon(t) },
        yAxis: { type: "value", name: "predicted", nameLocation: "middle", nameGap: 40, scale: true, ...axisCommon(t) },
        series: [
          { type: "scatter", symbolSize: 5, data: a.map((v, i) => [v, p[i]]), itemStyle: { color: t.series, opacity: 0.6 } },
          { type: "line", data: [[lo, lo], [hi, hi]], symbol: "none", silent: true, lineStyle: { color: t.ink3, type: "dashed", width: 1 } },
        ],
      };
    },
    [data],
  );
  return (
    <figure>
      <EChart build={build} height={240} label="Held-out actual versus predicted values" />
      <figcaption className="text-[11px] text-ink-3">Held-out test rows{data.sampled ? " (seeded sample of 2,000)" : ""}; dashed line = perfect prediction.</figcaption>
    </figure>
  );
}

export function RocCurve({ data }: { data: Rec }) {
  const build = useCallback(
    (t: Tokens) => {
      const fpr = nums(data.fpr);
      const tpr = nums(data.tpr);
      return {
        grid: grid(),
        tooltip: { ...tooltip(t), trigger: "axis" },
        xAxis: { type: "value", name: "false positive rate", nameLocation: "middle", nameGap: 26, min: 0, max: 1, ...axisCommon(t) },
        yAxis: { type: "value", name: "true positive rate", nameLocation: "middle", nameGap: 40, min: 0, max: 1, ...axisCommon(t) },
        series: [
          { type: "line", data: fpr.map((v, i) => [v, tpr[i]]), symbol: "none", lineStyle: { color: t.series, width: 2 } },
          { type: "line", data: [[0, 0], [1, 1]], symbol: "none", silent: true, lineStyle: { color: t.ink3, type: "dashed", width: 1 } },
        ],
      };
    },
    [data],
  );
  return (
    <figure>
      <EChart build={build} height={240} label={`ROC curve for class ${String(data.positive_class)} on held-out rows`} />
      <Legend items={[{ label: `selected model (positive class: ${String(data.positive_class)})`, swatch: "border-[var(--chart-1)]" }, { label: "chance", swatch: "border-dashed border-ink-3" }]} />
    </figure>
  );
}

export function ImportanceBars({ rows }: { rows: unknown[][] }) {
  const top = rows.slice(0, 15).reverse();
  const build = useCallback(
    (t: Tokens) => ({
      grid: { left: 120, right: 24, top: 8, bottom: 44 },
      tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
      xAxis: { type: "value", name: "drop in held-out score", nameLocation: "middle", nameGap: 26, ...axisCommon(t) },
      yAxis: { type: "category", data: top.map((r) => String(r[0])), ...axisCommon(t) },
      series: [{ type: "bar", data: top.map((r) => r[1]), barMaxWidth: 14, itemStyle: { color: t.series, borderRadius: [0, 4, 4, 0] } }],
    }),
    [top],
  );
  return <EChart build={build} height={Math.max(120, top.length * 24 + 48)} label="Permutation importance on held-out rows" />;
}

export function ForecastChart({ charts }: { charts: Rec }) {
  const build = useCallback(
    (t: Tokens) => {
      const series = (charts.series ?? {}) as Rec;
      const fc = (charts.forecast ?? {}) as Rec;
      const bt = (charts.backtest ?? {}) as Rec;
      const periods = strs(series.periods);
      const fPeriods = strs(fc.periods);
      const axis = [...periods, ...fPeriods.filter((p) => !periods.includes(p))];
      const at = (labels: string[], values: (number | null)[]) => {
        const m = new Map(labels.map((l, i) => [l, values[i] ?? null]));
        return axis.map((p) => m.get(p) ?? null);
      };
      const lower = at(fPeriods, nums(fc.lower));
      const upper = at(fPeriods, nums(fc.upper));
      return {
        grid: grid(),
        tooltip: { ...tooltip(t), trigger: "axis" },
        xAxis: { type: "category", data: axis, ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, hideOverlap: true } },
        yAxis: { type: "value", scale: true, ...axisCommon(t) },
        series: [
          { name: "history", type: "line", data: at(periods, nums(series.history)), symbol: "none", lineStyle: { color: t.series, width: 2 } },
          { name: "fitted (in-sample)", type: "line", data: at(periods, nums(series.fitted)), symbol: "none", lineStyle: { color: t.ink3, width: 1, type: "dotted" } },
          { name: "backtest (held-out)", type: "line", data: at(strs(bt.periods), nums(bt.mean)), symbol: "none", lineStyle: { color: t.neg, width: 2, type: "dashed" } },
          { name: "band-base", type: "line", data: lower, stack: "band", symbol: "none", lineStyle: { opacity: 0 }, silent: true, tooltip: { show: false } },
          { name: "interval", type: "line", data: upper.map((u, i) => (u === null || lower[i] === null ? null : u - (lower[i] as number))), stack: "band", symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { color: t.pos, opacity: 0.18 }, silent: true, tooltip: { show: false } },
          { name: "forecast", type: "line", data: at(fPeriods, nums(fc.mean)), symbol: "circle", symbolSize: 4, lineStyle: { color: t.pos, width: 2 }, itemStyle: { color: t.pos } },
        ],
      };
    },
    [charts],
  );
  const series = (charts.series ?? {}) as Rec;
  const fc = (charts.forecast ?? {}) as Rec;
  const bt = (charts.backtest ?? {}) as Rec;
  const level = typeof fc.level === "number" ? Math.round(fc.level * 100) : 95;
  return (
    <figure>
      <EChart build={build} height={280} label="Forecast with history, in-sample fit, last backtest and prediction interval" />
      <Legend
        items={[
          { label: "history", swatch: "border-[var(--chart-1)]" },
          { label: `fitted, in-sample (${String(series.fitted_model)}) — not evidence of accuracy`, swatch: "border-dotted border-ink-3" },
          { label: `last backtest, held-out (origin ${String(bt.origin)})`, swatch: "border-dashed border-[var(--chart-neg)]" },
          { label: `forecast with ${level}% prediction interval`, swatch: "border-[var(--chart-pos)]" },
        ]}
      />
    </figure>
  );
}
