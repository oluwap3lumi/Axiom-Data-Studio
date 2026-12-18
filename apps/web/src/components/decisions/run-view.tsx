"use client";

// Results of a decision run, read from the stored envelope. A decision table is shown only
// when the result passed the independent feasibility check; otherwise the status explains why.
import { useCallback } from "react";

import { EChart, type Tokens, axisCommon, tooltip } from "@/components/charts";
import { Panel, Tag } from "@/components/ui";
import type { DecisionRunOut, MonteCarloResult, SolveResult } from "@/lib/api/client";
import { formatNumber } from "@/lib/format";

const n = (v: number | null | undefined, d = 6) => (v === null || v === undefined ? "—" : formatNumber(v, d));
const STATUS: Record<string, { label: string; tone: "accent" | "warn" | "neutral" }> = {
  optimal: { label: "optimal", tone: "accent" },
  feasible: { label: "feasible, not proven optimal", tone: "warn" },
  infeasible: { label: "infeasible", tone: "warn" },
  unbounded: { label: "unbounded", tone: "warn" },
  time_limit: { label: "time limit, no solution", tone: "warn" },
  error: { label: "error", tone: "warn" },
};

function Status({ s }: { s: string }) {
  const x = STATUS[s] ?? { label: s.replaceAll("_", " "), tone: "neutral" as const };
  return <Tag tone={x.tone}>{x.label}</Tag>;
}

export function SolveView({ s, unit }: { s: SolveResult; unit?: string }) {
  return (
    <div className="space-y-3 text-[13px]">
      <p className="flex flex-wrap items-center gap-2">
        <Status s={s.status} />
        {s.objective_value != null && (
          <span>
            objective <strong>{n(s.objective_value)}</strong> {unit}
          </span>
        )}
        {s.gap != null && <span>gap {n(s.gap * 100, 3)}% (bound {n(s.best_bound)})</span>}
        <span className="text-ink-3">
          {s.problem_class} · {s.solver} · {n(s.runtime_s, 3)} s{s.nodes != null ? ` · ${s.nodes} nodes` : ""}
        </span>
      </p>
      {!s.recommendation_allowed && <p className="text-warn">No decision is shown: {s.status === "error" ? "the solver's answer failed Axiom's independent check." : `the model is ${STATUS[s.status]?.label ?? s.status}.`}</p>}
      {(s.notes ?? []).map((t, i) => (
        <p key={i} className="text-[12px] text-ink-3">
          {t}
        </p>
      ))}
      {s.recommendation_allowed && (
        <>
          <table className="w-full text-[12px]" aria-label="Decision">
            <thead className="text-left text-ink-3">
              <tr>
                <th scope="col">decision</th>
                <th scope="col" className="text-right">
                  value
                </th>
                <th scope="col" className="pl-2">unit</th>
                <th scope="col" className="text-right">
                  objective contribution
                </th>
                <th scope="col" className="text-right">
                  reduced cost
                </th>
              </tr>
            </thead>
            <tbody>
              {(s.variables ?? []).map((v) => (
                <tr key={v.name} className="border-t border-line">
                  <th scope="row" className="py-0.5 text-left font-normal">
                    {v.description || v.name}
                  </th>
                  <td className="text-right tabular-nums">{n(v.value)}</td>
                  <td className="pl-2">{v.unit}</td>
                  <td className="text-right tabular-nums">{n(v.objective_contribution)}</td>
                  <td className="text-right tabular-nums">{n(v.reduced_cost)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <table className="w-full text-[12px]" aria-label="Constraints">
            <thead className="text-left text-ink-3">
              <tr>
                <th scope="col">constraint</th>
                <th scope="col" className="text-right">
                  used
                </th>
                <th scope="col" className="text-right">
                  limit
                </th>
                <th scope="col" className="text-right">
                  slack
                </th>
                <th scope="col" className="text-right">
                  shadow price
                </th>
                <th scope="col" className="pl-3">binding</th>
              </tr>
            </thead>
            <tbody>
              {(s.constraints ?? []).map((c) => (
                <tr key={c.name} className="border-t border-line">
                  <th scope="row" className="py-0.5 text-left font-normal">
                    {c.name}
                  </th>
                  <td className="text-right tabular-nums">{n(c.lhs)}</td>
                  <td className="text-right tabular-nums">
                    {c.op} {n(c.rhs)} {c.unit}
                  </td>
                  <td className="text-right tabular-nums">{n(c.slack)}</td>
                  <td className="text-right tabular-nums">{n(c.shadow_price)}</td>
                  <td className="pl-3">{c.binding ? "yes" : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="text-[11px] text-ink-3">Reduced cost: how much a decision's value per unit would have to improve before using more of it pays off. Shadow price: gain per extra unit of a limit.</p>
          <p className="text-[11px] text-ink-3">Independent check: largest constraint violation {n(s.max_violation, 3)} (scaled), integrality {n(s.integrality_violation, 3)}.</p>
        </>
      )}
    </div>
  );
}

function SweepChart({ points, label }: { points: { value: number; objective: number | null }[]; label: string }) {
  const build = useCallback(
    (t: Tokens) => ({
      grid: { left: 64, right: 16, top: 16, bottom: 44 },
      tooltip: { ...tooltip(t), trigger: "axis" },
      xAxis: { type: "value", name: label, nameLocation: "middle", nameGap: 28, scale: true, ...axisCommon(t) },
      yAxis: { type: "value", name: "optimal objective", scale: true, ...axisCommon(t) },
      series: [{ type: "line", data: points.map((p) => [p.value, p.objective]), symbolSize: 7, connectNulls: false, lineStyle: { color: t.series, width: 2 }, itemStyle: { color: t.series } }],
    }),
    [points, label],
  );
  return <EChart build={build} height={240} label={`Optimal objective as ${label} changes; gaps mark infeasible points`} />;
}

function Histogram({ mc }: { mc: MonteCarloResult }) {
  const build = useCallback(
    (t: Tokens) => {
      const edges = mc.histogram?.edges ?? [];
      const counts = mc.histogram?.counts ?? [];
      return {
        grid: { left: 56, right: 16, top: 16, bottom: 44 },
        tooltip: { ...tooltip(t), trigger: "axis", axisPointer: { type: "shadow" } },
        xAxis: { type: "category", data: counts.map((_, i) => formatNumber(((edges[i] ?? 0) + (edges[i + 1] ?? 0)) / 2, 4)), name: "objective", nameLocation: "middle", nameGap: 28, ...axisCommon(t), axisLabel: { ...axisCommon(t).axisLabel, hideOverlap: true } },
        yAxis: { type: "value", name: "draws", ...axisCommon(t) },
        series: [{ type: "bar", data: counts, barCategoryGap: "6%", itemStyle: { color: t.series, borderRadius: [2, 2, 0, 0] } }],
      };
    },
    [mc],
  );
  return <EChart build={build} height={220} label="Distribution of the objective across Monte Carlo draws" />;
}

export function RunView({ run, objectiveUnit }: { run: DecisionRunOut; objectiveUnit?: string }) {
  const env = run.envelope;
  return (
    <Panel title={`${run.label} — revision ${run.revision}`} actions={<a className="text-[12px] text-accent hover:underline" href={`/api/axiom/decision-runs/${run.id}/export?format=csv`} download>CSV</a>}>
      {env.solve && <SolveView s={env.solve} unit={objectiveUnit} />}
      {env.sweep && (
        <div className="space-y-2">
          <SweepChart points={env.sweep.map((p) => ({ value: Number(p.value), objective: typeof p.objective === "number" ? p.objective : null }))} label={`${env.config.sweep?.axis.constraint ?? env.config.sweep?.axis.variable} (${env.config.sweep?.axis.target})`} />
          <table className="text-[12px]" aria-label="Sweep">
            <thead className="text-ink-3">
              <tr>
                <th scope="col" className="pr-4 text-left">
                  value
                </th>
                <th scope="col" className="pr-4 text-left">
                  status
                </th>
                <th scope="col" className="text-right">
                  optimal objective
                </th>
              </tr>
            </thead>
            <tbody>
              {env.sweep.map((p, i) => (
                <tr key={i} className="border-t border-line">
                  <td className="pr-4 tabular-nums">{n(Number(p.value))}</td>
                  <td className="pr-4">
                    <Status s={String(p.status)} />
                  </td>
                  <td className="text-right tabular-nums">{n(typeof p.objective === "number" ? p.objective : null)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="text-[11px] text-ink-3">Each point is a separate solve of the changed model.</p>
        </div>
      )}
      {env.scenarios && (
        <table className="w-full text-[12px]" aria-label="Scenario comparison">
          <thead className="text-left text-ink-3">
            <tr>
              <th scope="col">scenario</th>
              <th scope="col">status</th>
              <th scope="col" className="text-right">
                objective
              </th>
              <th scope="col">changes</th>
            </tr>
          </thead>
          <tbody>
            {env.scenarios.map((sc) => {
              const r = sc.result as SolveResult;
              return (
                <tr key={String(sc.name)} className="border-t border-line">
                  <th scope="row" className="py-0.5 text-left font-normal">
                    {String(sc.name)}
                  </th>
                  <td>
                    <Status s={r.status} />
                  </td>
                  <td className="text-right tabular-nums">{n(r.objective_value)}</td>
                  <td className="text-ink-3">{(sc.changes as { target: string; constraint?: string; variable?: string; value: number }[]).map((c) => `${c.constraint ?? c.variable} ${c.target} = ${c.value}`).join("; ") || "—"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {env.monte_carlo && (
        <div className="space-y-2 text-[13px]">
          <p>
            {env.monte_carlo.mode === "evaluate" ? "Fixed decision evaluated" : "Re-optimised"} over {env.monte_carlo.samples.toLocaleString()} draws (seed {env.monte_carlo.seed}): mean <strong>{n(env.monte_carlo.objective.mean)}</strong> ± {n(env.monte_carlo.objective.mc_se_mean, 3)} (Monte Carlo SE); 90% of draws between {n(env.monte_carlo.objective.p05)} and {n(env.monte_carlo.objective.p95)}.
          </p>
          <Histogram mc={env.monte_carlo} />
          {(env.monte_carlo.constraint_violation ?? []).length > 0 && (
            <table className="text-[12px]" aria-label="Constraint violation probability">
              <thead className="text-ink-3">
                <tr>
                  <th scope="col" className="pr-4 text-left">
                    constraint
                  </th>
                  <th scope="col" className="pr-4 text-right">
                    P(violated)
                  </th>
                  <th scope="col" className="text-right">
                    95% interval
                  </th>
                </tr>
              </thead>
              <tbody>
                {(env.monte_carlo.constraint_violation ?? []).map((c) => (
                  <tr key={String(c.constraint)} className="border-t border-line">
                    <td className="pr-4">{String(c.constraint)}</td>
                    <td className="pr-4 text-right tabular-nums">{n(Number(c.probability), 3)}</td>
                    <td className="text-right tabular-nums">
                      {n(Number(c.ci_low), 3)}–{n(Number(c.ci_high), 3)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <p className="text-[12px] text-ink-2">Sensitivity (rank correlation with the objective): {(env.monte_carlo.sensitivity ?? []).map((s) => `${String(s.input)} ${n(typeof s.rank_correlation === "number" ? s.rank_correlation : null, 3)}`).join("; ")}</p>
          {Object.keys(env.monte_carlo.statuses ?? {}).length > 0 && <p className="text-[12px]">Outcomes: {Object.entries(env.monte_carlo.statuses ?? {}).map(([k, v]) => `${k} ${v}`).join(", ")}</p>}
          {(env.monte_carlo.notes ?? []).map((t, i) => (
            <p key={i} className="text-[11px] text-ink-3">
              {t}
            </p>
          ))}
          <p className="text-[11px] text-ink-3">These results follow from the stated distributions. They are not forecasts or guarantees.</p>
        </div>
      )}
      <p className="mt-3 text-[11px] text-ink-3">
        Model {env.model.sha256.slice(0, 19)}… · environment {env.environment_hash.slice(0, 19)}… · {env.duration_ms} ms
      </p>
    </Panel>
  );
}
