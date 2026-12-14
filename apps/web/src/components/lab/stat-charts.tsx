"use client";

// Charts for statistical results. Every chart is drawn from bounded chart data stored in the
// result envelope (never recomputed in the browser) and every chart has a table view in the
// result's tables section. Single-series charts carry no legend; the panel title names them.
import { useCallback } from "react";

import { EChart, type Tokens, axisCommon, tooltip } from "@/components/charts";
import { formatNumber } from "@/lib/format";

type Json = unknown;
type Rec = Record<string, Json>;

const isRec = (v: Json): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const nums = (v: Json): (number | null)[] => (Array.isArray(v) ? v.map((x) => (typeof x === "number" ? x : null)) : []);
const strs = (v: Json): string[] => (Array.isArray(v) ? v.map((x) => String(x)) : []);

function grid() {
  return { left: 56, right: 16, top: 16, bottom: 40, containLabel: false };
}

function Histogram({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const edges = nums(data.edges);
      const counts = nums(data.counts);
      return {
      grid: grid(),
      tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
      xAxis: {
        type: "category",
        data: counts.map((_, i) => `${formatNumber(edges[i] ?? null, 4)} – ${formatNumber(edges[i + 1] ?? null, 4)}`),
        ...axisCommon(t),
        axisLabel: { ...axisCommon(t).axisLabel, hideOverlap: true },
      },
      yAxis: { type: "value", name: "count", ...axisCommon(t) },
      series: [{ type: "bar", data: counts, barCategoryGap: "8%", itemStyle: { color: t.series, borderRadius: [2, 2, 0, 0] } }],
      };
    },
    [data],
  );
  return <EChart build={build} height={200} label={label} />;
}

function Boxes({ raw, label }: { raw: Json[]; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const groups = raw.filter(isRec);
      return {
      grid: grid(),
      tooltip: {
        ...tooltip(t),
        trigger: "item",
        formatter: (p: { name: string; data: number[] }) =>
          `${p.name}<br/>max ${formatNumber(p.data[5] ?? null)}<br/>Q3 ${formatNumber(p.data[4] ?? null)}<br/>median ${formatNumber(p.data[3] ?? null)}<br/>Q1 ${formatNumber(p.data[2] ?? null)}<br/>min ${formatNumber(p.data[1] ?? null)}`,
      },
      xAxis: { type: "category", data: groups.map((g) => `${String(g.group)} (n=${String(g.n)})`), ...axisCommon(t) },
      yAxis: { type: "value", scale: true, ...axisCommon(t) },
      series: [
        {
          type: "boxplot",
          data: groups.map((g) => [g.min, g.q1, g.median, g.q3, g.max]),
          itemStyle: { color: t.surface, borderColor: t.series, borderWidth: 2 },
        },
      ],
      };
    },
    [raw],
  );
  return <EChart build={build} height={220} label={label} />;
}

function Qq({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const x = nums(data.theoretical);
      const y = nums(data.sample);
      // reference line through the quartiles (robust to tails)
      const q = (p: number) => Math.floor(p * (x.length - 1));
      const [x1, y1, x3, y3] = [x[q(0.25)] ?? 0, y[q(0.25)] ?? 0, x[q(0.75)] ?? 1, y[q(0.75)] ?? 1];
      const slope = x3 !== x1 ? (y3 - y1) / (x3 - x1) : 0;
      const lo = x[0] ?? -3;
      const hi = x[x.length - 1] ?? 3;
      return {
        grid: grid(),
        tooltip: { ...tooltip(t), trigger: "item" },
        xAxis: { type: "value", name: "theoretical normal quantile", nameLocation: "middle", nameGap: 26, ...axisCommon(t) },
        yAxis: { type: "value", name: "sample", scale: true, ...axisCommon(t) },
        series: [
          { type: "scatter", symbolSize: 8, data: x.map((v, i) => [v, y[i]]), itemStyle: { color: t.series, opacity: 0.75, borderColor: t.surface, borderWidth: 1 } },
          { type: "line", symbol: "none", data: [[lo, y1 + slope * (lo - x1)], [hi, y1 + slope * (hi - x1)]], lineStyle: { color: t.ink3, width: 2, type: "dashed" }, tooltip: { show: false } },
        ],
      };
    },
    [data],
  );
  return <EChart build={build} height={220} label={label} />;
}

function Bars({ raw, valueKey, label }: { raw: Json[]; valueKey: string; label: string }) {
  const bars = raw.filter(isRec).slice(0, 50);
  const build = useCallback(
    (t: Tokens) => {
      const bars = raw.filter(isRec).slice(0, 50);
      return {
      grid: { ...grid(), left: 120 },
      tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
      xAxis: { type: "value", ...axisCommon(t) },
      yAxis: { type: "category", inverse: true, data: bars.map((b) => String(b.label)), ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, width: 110, overflow: "truncate" } },
      series: [{ type: "bar", data: bars.map((b) => (typeof b[valueKey] === "number" ? b[valueKey] : Number(b[valueKey] ?? 0))), barCategoryGap: "20%", itemStyle: { color: t.series, borderRadius: [0, 2, 2, 0] } }],
      };
    },
    [raw, valueKey],
  );
  return <EChart build={build} height={Math.min(40 + bars.length * 22, 420)} label={label} />;
}

function Line({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const x = strs(data.x);
      const y = nums(data.y);
      const flagged = Array.isArray(data.flagged) ? data.flagged.map(Boolean) : [];
      return {
      grid: grid(),
      tooltip: { ...tooltip(t), trigger: "axis" },
      xAxis: { type: "category", data: x, ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, hideOverlap: true } },
      yAxis: { type: "value", scale: true, name: typeof data.unit === "string" ? data.unit : undefined, ...axisCommon(t) },
      series: [
        {
          type: "line",
          data: y,
          connectNulls: false,
          symbolSize: 8,
          lineStyle: { color: t.series, width: 2 },
          itemStyle: { color: t.series, borderColor: t.surface, borderWidth: 2 },
        },
        ...(flagged.some(Boolean)
          ? [{ type: "scatter", name: "flagged", data: y.map((v, i) => (flagged[i] ? v : null)), symbolSize: 12, itemStyle: { color: t.neg, borderColor: t.surface, borderWidth: 2 } }]
          : []),
      ],
      };
    },
    [data],
  );
  return <EChart build={build} height={220} label={label} />;
}

function Matrix({ data, label }: { data: Rec; label: string }) {
  const n = strs(data.variables).length;
  const build = useCallback(
    (t: Tokens) => {
      const vars = strs(data.variables);
      const values = Array.isArray(data.values) ? (data.values as Json[]).map(nums) : [];
      return {
      grid: { left: 100, right: 60, top: 10, bottom: 70 },
      tooltip: { ...tooltip(t), formatter: (p: { data: [number, number, number | null] }) => `${vars[p.data[1]]} × ${vars[p.data[0]]}: ${formatNumber(p.data[2], 3)}` },
      xAxis: { type: "category", data: vars, ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, rotate: 30 } },
      yAxis: { type: "category", data: vars, ...axisCommon(t) },
      visualMap: { min: -1, max: 1, calculable: false, orient: "vertical", right: 0, top: "middle", itemHeight: 120, inRange: { color: [t.neg, t.mid, t.pos] }, textStyle: { color: t.ink3 } },
      series: [{ type: "heatmap", data: values.flatMap((row, i) => row.map((v, j) => [j, i, v])), itemStyle: { borderColor: t.surface, borderWidth: 2 }, label: { show: vars.length <= 8, formatter: (p: { data: [number, number, number | null] }) => formatNumber(p.data[2], 2), color: t.ink, fontSize: 11 } }],
      };
    },
    [data],
  );
  return <EChart build={build} height={Math.max(200, 40 + n * 30)} label={label} />;
}

function Residuals({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const fx = nums(data.fitted);
      const ry = nums(data.residuals);
      return {
      grid: grid(),
      tooltip: { ...tooltip(t), trigger: "item" },
      xAxis: { type: "value", name: "fitted", nameLocation: "middle", nameGap: 26, scale: true, ...axisCommon(t) },
      yAxis: { type: "value", name: "residual", ...axisCommon(t) },
      series: [
        { type: "scatter", symbolSize: 8, data: fx.map((v, i) => [v, ry[i]]), itemStyle: { color: t.series, opacity: 0.6, borderColor: t.surface, borderWidth: 1 }, markLine: { silent: true, symbol: "none", data: [{ yAxis: 0 }], lineStyle: { color: t.ink3, type: "dashed", width: 2 } } },
      ],
      };
    },
    [data],
  );
  return <EChart build={build} height={220} label={label} />;
}

function ChartBox({ title, note, children }: { title: string; note?: string; children: React.ReactNode }) {
  return (
    <figure className="rounded-md border border-line p-3">
      <figcaption className="mb-1 text-[12px] font-semibold text-ink-2">{title}</figcaption>
      {children}
      {note && <p className="mt-1 text-[11px] text-ink-3">{note}</p>}
    </figure>
  );
}

/** Love plot: |SMD| per covariate before and after weighting, reference line at 0.1. */
function Balance({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const cov = strs(data.covariates);
      const raw = nums(data.raw).map((v) => (v === null ? null : Math.abs(v)));
      const wt = nums(data.weighted).map((v) => (v === null ? null : Math.abs(v)));
      return {
        grid: { left: 110, right: 24, top: 12, bottom: 40 },
        tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
        xAxis: { type: "value", name: "|standardised mean difference|", nameLocation: "middle", nameGap: 26, min: 0, ...axisCommon(t) },
        yAxis: { type: "category", data: cov, ...axisCommon(t) },
        series: [
          { name: "unweighted", type: "scatter", data: raw, symbol: "circle", symbolSize: 9, itemStyle: { color: t.neg } },
          { name: "weighted", type: "scatter", data: wt, symbol: "diamond", symbolSize: 10, itemStyle: { color: t.series }, markLine: { silent: true, symbol: "none", lineStyle: { color: t.ink3, type: "dashed" }, data: [{ xAxis: 0.1 }], label: { show: false } } },
        ],
      };
    },
    [data],
  );
  return <EChart build={build} height={Math.max(120, strs(data.covariates).length * 26 + 56)} label={label} />;
}

/** DiD: group means by period, with the first post-treatment period marked. */
function ByPeriod({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => ({
      grid: grid(),
      tooltip: { ...tooltip(t), trigger: "axis" },
      xAxis: { type: "category", data: strs(data.periods), ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, hideOverlap: true } },
      yAxis: { type: "value", scale: true, ...axisCommon(t) },
      series: [
        { name: "treated", type: "line", data: nums(data.treated), symbol: "circle", symbolSize: 7, lineStyle: { color: t.series, width: 2 }, itemStyle: { color: t.series }, markLine: { silent: true, symbol: "none", lineStyle: { color: t.ink3, type: "dashed" }, data: [{ xAxis: String(data.post_start) }], label: { formatter: "treatment starts", color: t.ink3, fontSize: 10 } } },
        { name: "comparison", type: "line", data: nums(data.comparison), symbol: "rect", symbolSize: 7, lineStyle: { color: t.mid, width: 2, type: "dashed" }, itemStyle: { color: t.mid } },
      ],
    }),
    [data],
  );
  return <EChart build={build} height={220} label={label} />;
}

/** Mechanistic fit: observed points, model trajectory, holdout boundary. */
function Trajectory({ data, label }: { data: Rec; label: string }) {
  const build = useCallback(
    (t: Tokens) => {
      const x = nums(data.time);
      const obs = nums(data.observed);
      const model = nums(data.model);
      const hold = typeof data.holdout_from === "number" ? data.holdout_from : null;
      return {
        grid: { left: 56, right: 16, top: 16, bottom: 44 },
        tooltip: { ...tooltip(t), trigger: "axis" },
        xAxis: { type: "value", name: `time (${String(data.time_unit)})`, nameLocation: "middle", nameGap: 28, scale: true, ...axisCommon(t) },
        yAxis: { type: "value", name: String(data.state_unit), scale: true, ...axisCommon(t) },
        series: [

          {
            name: "model",
            type: "line",
            data: x.map((v, i) => [v, model[i]]),
            symbol: "none",
            lineStyle: { color: t.series, width: 2 },
            ...(hold !== null ? { markLine: { silent: true, symbol: "none", lineStyle: { color: t.neg, type: "dashed" }, data: [{ xAxis: hold }], label: { formatter: "holdout →", color: t.ink3, fontSize: 10 } } } : {}),
          },
          { name: "observed", type: "scatter", z: 3, data: x.map((v, i) => [v, obs[i]]), symbolSize: 6, itemStyle: { color: t.ink2, borderColor: t.surface, borderWidth: 1 } },
        ],
      };
    },
    [data],
  );
  return <EChart build={build} height={240} label={label} />;
}

/** Renders the known chart payloads of a statistical result (bounded data). */
export function ResultCharts({ charts }: { charts: Record<string, Json> }) {
  const out: React.ReactNode[] = [];
  const hists = Array.isArray(charts.histograms) ? charts.histograms.filter(isRec).slice(0, 6) : [];
  for (const [i, h] of hists.entries()) {
    const group = Array.isArray(h.group) && h.group.length ? ` (${h.group.map(String).join(", ")})` : "";
    out.push(
      <ChartBox key={`h${i}`} title={`Distribution of ${String(h.variable)}${group}`} note={typeof h.unit === "string" ? `Unit: ${h.unit}` : undefined}>
        <Histogram data={h} label={`Histogram of ${String(h.variable)}`} />
      </ChartBox>,
    );
  }
  if (isRec(charts.histogram)) out.push(<ChartBox key="h" title="Distribution"><Histogram data={charts.histogram} label="Histogram" /></ChartBox>);
  if (Array.isArray(charts.groups) && charts.groups.length) out.push(<ChartBox key="g" title="Groups (box plot)" note="Box: quartiles; whiskers: min–max."><Boxes raw={charts.groups} label="Box plot by group" /></ChartBox>);
  if (isRec(charts.qq) && Array.isArray(charts.qq.sample)) out.push(<ChartBox key="q" title="Normal Q–Q plot" note="Points near the dashed line are consistent with normality; curvature indicates skew or heavy tails."><Qq data={charts.qq} label="Normal Q–Q plot" /></ChartBox>);
  if (Array.isArray(charts.bars) && charts.bars.length) {
    const first = charts.bars.find(isRec);
    const key = first && "count" in first ? "count" : first && "pct_null" in first ? "pct_null" : "value";
    out.push(<ChartBox key="b" title={key === "pct_null" ? "Missing (% NULL) by column" : "Values"}><Bars raw={charts.bars} valueKey={key} label="Bar chart" /></ChartBox>);
  }
  if (isRec(charts.line)) out.push(<ChartBox key="l" title="Over time" note={charts.line.incomplete_last ? "The last period may be incomplete." : undefined}><Line data={charts.line} label="Line chart over time" /></ChartBox>);
  if (isRec(charts.heatmap) && Array.isArray(charts.heatmap.variables)) out.push(<ChartBox key="m" title="Correlation matrix"><Matrix data={charts.heatmap} label="Correlation heatmap" /></ChartBox>);
  if (isRec(charts.residuals_vs_fitted)) out.push(<ChartBox key="r" title="Residuals vs fitted" note={charts.residuals_vs_fitted.sampled ? "Evenly spaced subsample of 2,000 points." : "Look for curvature (non-linearity) or a funnel shape (non-constant variance)."}><Residuals data={charts.residuals_vs_fitted} label="Residuals versus fitted values" /></ChartBox>);
  if (isRec(charts.waterfall) && Array.isArray(charts.waterfall.steps)) {
    out.push(<ChartBox key="w" title="Contributions to the change"><Bars raw={charts.waterfall.steps} valueKey="value" label="Contributions" /></ChartBox>);
  }
  if (isRec(charts.balance) && Array.isArray(charts.balance.covariates) && charts.balance.covariates.length)
    out.push(<ChartBox key="bal" title="Covariate balance" note="Circles: unweighted; diamonds: inverse-probability weighted. Dashed line: |SMD| = 0.1."><Balance data={charts.balance} label="Covariate balance before and after weighting" /></ChartBox>);
  if (isRec(charts.by_period)) out.push(<ChartBox key="did" title="Group means by period" note="Solid: treated; dashed: comparison. Parallel pre-period lines are consistent with, but do not prove, parallel trends."><ByPeriod data={charts.by_period} label="Treated and comparison means by period" /></ChartBox>);
  if (isRec(charts.trajectory)) out.push(<ChartBox key="traj" title="Observed vs model trajectory" note="Grey points: observations; line: calibrated model; points right of the dashed line were held out of calibration."><Trajectory data={charts.trajectory} label="Observed values and calibrated model trajectory" /></ChartBox>);
  if (!out.length) return null;
  return <div className="grid gap-3 lg:grid-cols-2">{out}</div>;
}
