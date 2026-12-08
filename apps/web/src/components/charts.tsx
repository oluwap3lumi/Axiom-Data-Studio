"use client";

import { BarChart, BoxplotChart, HeatmapChart, LineChart, ScatterChart } from "echarts/charts";
import { GridComponent, MarkLineComponent, TooltipComponent, VisualMapComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useRef, useSyncExternalStore } from "react";

import type { ColumnProfile, ScatterResult, Schemas } from "@/lib/api/client";
import { cellText, formatNumber } from "@/lib/format";

echarts.use([BarChart, BoxplotChart, HeatmapChart, LineChart, ScatterChart, GridComponent, MarkLineComponent, TooltipComponent, VisualMapComponent, CanvasRenderer]);

export type Tokens = Record<"ink" | "ink2" | "ink3" | "grid" | "surface" | "series" | "neg" | "pos" | "mid", string>;

function readTokens(): Tokens {
  const cs = getComputedStyle(document.documentElement);
  const v = (n: string) => cs.getPropertyValue(n).trim();
  return {
    ink: v("--ink"),
    ink2: v("--ink-2"),
    ink3: v("--ink-3"),
    grid: v("--chart-grid"),
    surface: v("--surface"),
    series: v("--chart-1"),
    neg: v("--chart-neg"),
    pos: v("--chart-pos"),
    mid: v("--chart-mid"),
  };
}

function subscribeTheme(cb: () => void) {
  const obs = new MutationObserver(cb);
  obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  return () => obs.disconnect();
}

function useThemeKey(): string {
  return useSyncExternalStore(subscribeTheme, () => document.documentElement.dataset.theme ?? "light", () => "light");
}

/** Thin ECharts wrapper: owns init/resize/dispose; re-renders on option or theme change. */
export function EChart({ build, height, label }: { build: (t: Tokens) => echarts.EChartsCoreOption; height: number; label: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const theme = useThemeKey();
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const chart = echarts.init(el, undefined, { renderer: "canvas" });
    chart.setOption(build(readTokens()));
    const ro = new ResizeObserver(() => chart.resize());
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.dispose();
    };
  }, [build, theme]);
  return <div ref={ref} role="img" aria-label={label} style={{ height }} className="w-full" />;
}

export const axisCommon = (t: Tokens) => ({
  axisLine: { lineStyle: { color: t.grid } },
  axisTick: { show: false },
  axisLabel: { color: t.ink3, fontSize: 11 },
  splitLine: { lineStyle: { color: t.grid } },
  nameTextStyle: { color: t.ink3, fontSize: 11 },
});

export const tooltip = (t: Tokens) => ({
  backgroundColor: t.surface,
  borderColor: t.grid,
  textStyle: { color: t.ink, fontSize: 12 },
  confine: true,
});

export function Histogram({ column }: { column: ColumnProfile }) {
  const h = column.numeric?.histogram;
  if (!h) return null;
  const unit = column.unit ? ` (${column.unit})` : "";
  const labels = h.counts.map((_, i) => `${formatNumber(h.bin_edges[i] ?? null, 4)} – ${formatNumber(h.bin_edges[i + 1] ?? null, 4)}`);
  const build = (t: Tokens): echarts.EChartsCoreOption => ({
    animation: false,
    grid: { left: 48, right: 12, top: 12, bottom: 44 },
    tooltip: {
      ...tooltip(t),
      trigger: "axis",
      axisPointer: { type: "shadow" },
      formatter: (p: { dataIndex: number }[]) => {
        const i = p[0]?.dataIndex ?? 0;
        return `${labels[i]}${unit}<br/><b>${(h.counts[i] ?? 0).toLocaleString()}</b> rows`;
      },
    },
    xAxis: { type: "category", data: labels, name: `${column.name}${unit}`, nameLocation: "middle", nameGap: 28, ...axisCommon(t), axisLabel: { show: false } },
    yAxis: { type: "value", name: "rows", minInterval: 1, ...axisCommon(t) },
    series: [{ type: "bar", data: h.counts, barCategoryGap: "8%", itemStyle: { color: t.series, borderRadius: [4, 4, 0, 0] } }],
  });
  return (
    <figure>
      <EChart build={build} height={200} label={`Histogram of ${column.name}`} />
      <figcaption className="text-[11px] text-ink-3">
        {h.counts.length} equal-width bins over {h.n.toLocaleString()} finite values (last bin closed). Nulls, NaN and
        infinities excluded.
      </figcaption>
      <details className="mt-1 text-[12px]">
        <summary className="cursor-pointer text-ink-2">Histogram table</summary>
        <table className="data-table mt-1" aria-label={`Histogram bins for ${column.name}`}>
          <thead>
            <tr>
              <th scope="col">Bin{unit}</th>
              <th scope="col" className="r">
                Rows
              </th>
            </tr>
          </thead>
          <tbody>
            {labels.map((l, i) => (
              <tr key={l + i}>
                <td className="num">{l}</td>
                <td className="num r">{(h.counts[i] ?? 0).toLocaleString()}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

export function BoxSummary({ column }: { column: ColumnProfile }) {
  const b = column.numeric?.box;
  if (!b) return null;
  const build = (t: Tokens): echarts.EChartsCoreOption => ({
    animation: false,
    grid: { left: 12, right: 12, top: 8, bottom: 24 },
    tooltip: { ...tooltip(t), trigger: "item", formatter: () => `whiskers ${formatNumber(b.whisker_low)} – ${formatNumber(b.whisker_high)}<br/>Q1 ${formatNumber(b.q1)} · median ${formatNumber(b.median)} · Q3 ${formatNumber(b.q3)}` },
    xAxis: { type: "value", scale: true, ...axisCommon(t) },
    yAxis: { type: "category", data: [column.name], show: false },
    series: [
      {
        type: "boxplot",
        data: [[b.whisker_low, b.q1, b.median, b.q3, b.whisker_high]],
        itemStyle: { color: t.surface, borderColor: t.series, borderWidth: 2 },
        boxWidth: [14, 28],
      },
    ],
  });
  return (
    <figure>
      <EChart build={build} height={84} label={`Box summary of ${column.name}`} />
      <figcaption className="text-[11px] text-ink-3">
        Whiskers at the most extreme values within {b.fence_rule}. Outliers: {b.outlier_low_count.toLocaleString()} below,{" "}
        {b.outlier_high_count.toLocaleString()} above (counts only; individual points are not plotted).
      </figcaption>
    </figure>
  );
}

export function TopValues({ column }: { column: ColumnProfile }) {
  const c = column.categorical;
  if (!c || c.top_values.length === 0) return null;
  const items = [...c.top_values].reverse();
  const build = (t: Tokens): echarts.EChartsCoreOption => ({
    animation: false,
    grid: { left: 8, right: 48, top: 4, bottom: 4, containLabel: true },
    tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
    xAxis: { type: "value", show: false },
    yAxis: { type: "category", data: items.map((v) => cellText(v.value)), ...axisCommon(t), axisLabel: { color: t.ink2, fontSize: 11, width: 140, overflow: "truncate" } },
    series: [
      {
        type: "bar",
        data: items.map((v) => v.count),
        barCategoryGap: "20%",
        itemStyle: { color: t.series, borderRadius: [0, 4, 4, 0] },
        label: { show: true, position: "right", color: t.ink2, fontSize: 11 },
      },
    ],
  });
  return (
    <figure>
      <EChart build={build} height={Math.max(80, items.length * 20 + 12)} label={`Most frequent values of ${column.name}`} />
      <figcaption className="text-[11px] text-ink-3">
        Top {c.top_values.length} of {column.distinct_count.toLocaleString()} distinct non-null values
        {c.other_count > 0 ? `; ${c.other_count.toLocaleString()} rows in other values` : ""}. Ties ordered by value.
      </figcaption>
    </figure>
  );
}

export function CorrelationHeatmap({ correlation }: { correlation: Schemas["CorrelationSummary"] }) {
  const cols = correlation.columns;
  const idx = new Map(cols.map((c, i) => [c, i]));
  const cells: [number, number, number | null, number, string | null][] = [];
  for (const p of correlation.pairs) {
    const x = idx.get(p.x) ?? 0;
    const y = idx.get(p.y) ?? 0;
    cells.push([x, y, p.r ?? null, p.n_pairs, p.undefined_reason ?? null], [y, x, p.r ?? null, p.n_pairs, p.undefined_reason ?? null]);
  }
  const build = (t: Tokens): echarts.EChartsCoreOption => ({
    animation: false,
    grid: { left: 8, right: 8, top: 8, bottom: 8, containLabel: true },
    tooltip: {
      ...tooltip(t),
      formatter: (p: { data: [number, number, number | null, number, string | null] }) => {
        const [x, y, r, n, reason] = p.data;
        return `${cols[x]} × ${cols[y]}<br/>r = <b>${r === null ? "undefined" : r.toFixed(3)}</b>${reason ? ` (${reason})` : ""}<br/>paired n = ${n.toLocaleString()}`;
      },
    },
    xAxis: { type: "category", data: cols, ...axisCommon(t), axisLabel: { color: t.ink2, fontSize: 11, rotate: 30 } },
    yAxis: { type: "category", data: cols, ...axisCommon(t), axisLabel: { color: t.ink2, fontSize: 11 } },
    visualMap: { show: false, min: -1, max: 1, dimension: 2, inRange: { color: [t.neg, t.mid, t.pos] } },
    series: [
      {
        type: "heatmap",
        data: cells.map((c) => (c[2] === null ? { value: c, itemStyle: { color: t.surface, borderColor: t.grid } } : c)),
        itemStyle: { borderColor: t.surface, borderWidth: 2 },
        label: {
          show: cols.length <= 8,
          fontSize: 11,
          formatter: (p: { data: unknown }) => {
            const d = (Array.isArray(p.data) ? p.data : (p.data as { value: unknown[] }).value) as (number | null)[];
            const r = d[2];
            if (r === null || r === undefined) return "{muted|n/a}";
            return Math.abs(r) >= 0.5 ? `{strong|${r.toFixed(2)}}` : `{plain|${r.toFixed(2)}}`;
          },
          rich: { strong: { color: "#ffffff", fontWeight: 600 }, plain: { color: t.ink }, muted: { color: t.ink3 } },
        },
      },
    ],
  });
  return (
    <figure>
      <EChart build={build} height={Math.max(220, cols.length * 34 + 60)} label="Pearson correlation matrix" />
      <figcaption className="text-[11px] text-ink-3">
        Pearson r on pairwise-complete finite values; colour scale fixed at −1 ({" "}warm) … 0 (grey) … +1 (cool).
        Diagonal (a column with itself) omitted. Association only — not evidence of causation.
        {(correlation.omitted_columns?.length ?? 0) > 0 && ` Omitted (column cap): ${correlation.omitted_columns?.join(", ")}.`}
      </figcaption>
      <details className="mt-1 text-[12px]">
        <summary className="cursor-pointer text-ink-2">Correlation table</summary>
        <table className="data-table mt-1" aria-label="Correlation pairs">
          <thead>
            <tr>
              <th scope="col">Column X</th>
              <th scope="col">Column Y</th>
              <th scope="col" className="r">
                r
              </th>
              <th scope="col" className="r">
                Paired n
              </th>
              <th scope="col">Note</th>
            </tr>
          </thead>
          <tbody>
            {correlation.pairs.map((p) => (
              <tr key={`${p.x}|${p.y}`}>
                <td>{p.x}</td>
                <td>{p.y}</td>
                <td className="num r">{p.r === null || p.r === undefined ? "—" : p.r.toFixed(4)}</td>
                <td className="num r">{p.n_pairs.toLocaleString()}</td>
                <td className="text-ink-3">{p.undefined_reason ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

export function ScatterPlot({ data, units }: { data: ScatterResult; units: Record<string, string | null | undefined> }) {
  const ux = units[data.x] ? ` (${units[data.x]})` : "";
  const uy = units[data.y] ? ` (${units[data.y]})` : "";
  const build = (t: Tokens): echarts.EChartsCoreOption => ({
    animation: false,
    grid: { left: 56, right: 16, top: 12, bottom: 44 },
    tooltip: {
      ...tooltip(t),
      trigger: "item",
      formatter: (p: { data: [number, number] }) =>
        `${data.x}${ux}: <b>${formatNumber(p.data[0])}</b><br/>${data.y}${uy}: <b>${formatNumber(p.data[1])}</b>`,
    },
    xAxis: { type: "value", scale: true, name: `${data.x}${ux}`, nameLocation: "middle", nameGap: 28, ...axisCommon(t) },
    yAxis: { type: "value", scale: true, name: `${data.y}${uy}`, ...axisCommon(t) },
    series: [
      {
        type: "scatter",
        data: data.points,
        symbolSize: 8,
        itemStyle: { color: t.series, opacity: 0.55, borderColor: t.surface, borderWidth: 1 },
        large: data.points.length > 2000,
      },
    ],
  });
  return (
    <figure>
      <EChart build={build} height={300} label={`Scatter plot of ${data.y} against ${data.x}`} />
      <figcaption className="text-[11px] text-ink-3">
        {data.sampled
          ? `Showing a seeded random sample of ${data.points.length.toLocaleString()} of ${data.n_pairs.toLocaleString()} rows with finite values in both columns (seed ${data.sample_seed}).`
          : `All ${data.n_pairs.toLocaleString()} rows with finite values in both columns.`}{" "}
        Association only — not evidence of causation.
      </figcaption>
      <details className="mt-1 text-[12px]">
        <summary className="cursor-pointer text-ink-2">Point table (first 100)</summary>
        <table className="data-table mt-1" aria-label="Scatter points">
          <thead>
            <tr>
              <th scope="col" className="r">
                {data.x}
                {ux}
              </th>
              <th scope="col" className="r">
                {data.y}
                {uy}
              </th>
            </tr>
          </thead>
          <tbody>
            {data.points.slice(0, 100).map(([px, py], i) => (
              <tr key={i}>
                <td className="num r">{formatNumber(px)}</td>
                <td className="num r">{formatNumber(py)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}
