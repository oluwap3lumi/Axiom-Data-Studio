"use client";

// Mechanistic lab: curated templates with explicit equations and units. Simulate without
// data (numerical vs analytic solution), or calibrate to observations in the runner with a
// time-ordered holdout. Fixed parameters are structural assumptions; fitted ones are
// empirical estimates with uncertainty.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { EChart, type Tokens, axisCommon, tooltip } from "@/components/charts";
import { ResultView } from "@/components/lab/result-view";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, ScrollArea, StateBadge, Tabs, Tag } from "@/components/ui";
import { type Job, type SimulationResult, type TemplateInfo, TERMINAL_JOB_STATES, apiGet, apiPost } from "@/lib/api/client";
import { useAnalysisResult, useAnalysisResults, useDatasets, useJob, useProject } from "@/lib/api/hooks";
import { formatDateTime, formatNumber } from "@/lib/format";

type Mode = "simulate" | "fit";
type P = { value: string; unit: string; fit: boolean; lower: string; upper: string };
const TIME_UNITS = ["s", "min", "h", "day", "week"] as const;
const selectCls = "mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label className="block text-[13px]">
      <span className="text-[12px] text-ink-2">{label}</span>
      {children}
      {hint && <span className="mt-0.5 block text-[11px] text-ink-3">{hint}</span>}
    </label>
  );
}

function defaultUnit(dimension: string, timeUnit: string, stateUnit: string): string {
  return dimension === "rate" ? `1/${timeUnit}` : dimension === "state" ? stateUnit : `${stateUnit}/${timeUnit}`;
}

function SimChart({ sim }: { sim: SimulationResult }) {
  const build = useCallback(
    (t: Tokens) => ({
      grid: { left: 56, right: 16, top: 16, bottom: 44 },
      tooltip: { ...tooltip(t), trigger: "axis" },
      xAxis: { type: "value", name: `time (${sim.time_unit})`, nameLocation: "middle", nameGap: 28, ...axisCommon(t) },
      yAxis: { type: "value", name: sim.state_unit, scale: true, ...axisCommon(t) },
      series: [
        { name: "numerical", type: "line", data: sim.times.map((x, i) => [x, sim.values[i]]), symbol: "none", lineStyle: { color: t.series, width: 2 } },
        ...(sim.analytic ? [{ name: "analytic", type: "line", data: sim.times.map((x, i) => [x, sim.analytic?.[i] ?? null]), symbol: "none", lineStyle: { color: t.neg, width: 1.5, type: "dashed" } }] : []),
      ],
    }),
    [sim],
  );
  return <EChart build={build} height={240} label="Simulated trajectory (numerical solution, with the analytic solution dashed where available)" />;
}

export default function MechanisticPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const templates = useQuery({ queryKey: ["mech-templates"], queryFn: ({ signal }) => apiGet<TemplateInfo[]>("/mechanistic/templates", { signal }), staleTime: Infinity });
  const history = useAnalysisResults(projectId);
  const qc = useQueryClient();
  const [mode, setMode] = useState<Mode>("simulate");
  const [templateId, setTemplateId] = useState("first_order_decay");
  const [timeUnit, setTimeUnit] = useState("day");
  const [stateUnit, setStateUnit] = useState("units");
  const [params, setParams] = useState<Record<string, P>>({});
  const [method, setMethod] = useState("LSODA");
  const [rtol, setRtol] = useState("1e-6");
  const [initial, setInitial] = useState("100");
  const [horizon, setHorizon] = useState("30");
  const [demand, setDemand] = useState("10");
  const [sim, setSim] = useState<SimulationResult | null>(null);
  const [simError, setSimError] = useState<unknown>(null);
  const [datasetId, setDatasetId] = useState("");
  const [timeCol, setTimeCol] = useState("");
  const [stateCol, setStateCol] = useState("");
  const [driverCol, setDriverCol] = useState("");
  const [fitInitial, setFitInitial] = useState(true);
  const [holdout, setHoldout] = useState("0.2");
  const [review, setReview] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const job = useJob(jobId);
  const jobActive = Boolean(jobId) && !(job.data && TERMINAL_JOB_STATES.has(job.data.state));
  const runResultId = job.data?.state === "succeeded" ? String((job.data.result as Record<string, unknown> | null)?.analysis_result_id ?? "") || null : null;
  const shownId = historyId ?? runResultId;
  const result = useAnalysisResult(shownId);
  useEffect(() => {
    if (runResultId) void qc.invalidateQueries({ queryKey: ["analysis-results", projectId] });
  }, [runResultId, qc, projectId]);

  const tpl = templates.data?.find((t) => t.id === templateId);
  const pdefs = (tpl?.parameters ?? []) as { name: string; dimension: string; lower: number; upper: number; description: string }[];
  const pv = (name: string, dimension: string): P => params[name] ?? { value: dimension === "rate" ? "0.1" : dimension === "state" ? "0" : "10", unit: defaultUnit(dimension, timeUnit, stateUnit), fit: mode === "fit" && dimension !== "state", lower: "", upper: "" };
  const setP = (name: string, dimension: string, patch: Partial<P>) => {
    setParams({ ...params, [name]: { ...pv(name, dimension), ...patch } });
    setReview(false);
  };
  const paramPayload = Object.fromEntries(
    pdefs.map((d) => {
      const p = pv(d.name, d.dimension);
      return [d.name, { value: Number(p.value), unit: p.unit, fit: mode === "fit" && p.fit, ...(p.lower !== "" ? { lower: Number(p.lower) } : {}), ...(p.upper !== "" ? { upper: Number(p.upper) } : {}) }];
    }),
  );
  const solver = { method, rtol: Number(rtol), atol: Number(rtol) * 1e-3 };
  const items = datasets.data?.items ?? [];
  const dataset = items.find((d) => d.id === datasetId) ?? items[0];
  const columns = dataset?.latest_version?.dataset_schema.columns ?? [];
  const numericCols = columns.filter((c) => ["integer", "float", "decimal"].includes(c.logical_type));
  const fitConfig = {
    template: templateId,
    time_unit: timeUnit,
    state_unit: stateUnit,
    parameters: paramPayload,
    solver,
    time_column: timeCol,
    state_column: stateCol,
    ...(tpl?.driver ? { driver_column: driverCol } : {}),
    initial: { fit: fitInitial },
    holdout_fraction: Number(holdout),
  };
  const mechHistory = (history.data?.items ?? []).filter((h) => h.method_id === "mech.fit");

  const runSim = async () => {
    setSimError(null);
    try {
      const h = Number(horizon);
      setSim(
        await apiPost<SimulationResult>("/mechanistic/simulate", {
          template: templateId,
          time_unit: timeUnit,
          state_unit: stateUnit,
          parameters: paramPayload,
          solver,
          initial: Number(initial),
          horizon: h,
          points: 201,
          ...(tpl?.driver ? { demand: [[0, Number(demand)], [h, Number(demand)]] } : {}),
        }),
      );
    } catch (e) {
      setSim(null);
      setSimError(e);
    }
  };
  const runFit = async () => {
    if (!dataset?.latest_version) return;
    setError(null);
    try {
      const j = await apiPost<Job>(`/dataset-versions/${dataset.latest_version.id}/analysis-runs`, { method_id: "mech.fit", config: fitConfig });
      setJobId(j.id);
      setHistoryId(null);
      setReview(false);
    } catch (e) {
      setError(e);
    }
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title="Mechanistic lab"
        subtitle="Curated models with explicit equations and units. Fixed parameters are your structural assumptions; fitted parameters are empirical estimates with uncertainty."
        crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
      />
      {templates.isLoading ? (
        <Loading />
      ) : (
        <div className="grid gap-4 xl:grid-cols-[440px_1fr]">
          <div className="space-y-4">
            <Panel title="Model">
              <div className="space-y-3">
                <Field label="Template">
                  <select aria-label="Template" className={selectCls} value={templateId} onChange={(e) => (setTemplateId(e.target.value), setParams({}), setSim(null), setReview(false))}>
                    {(templates.data ?? []).map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.title}
                      </option>
                    ))}
                  </select>
                </Field>
                {tpl && (
                  <div className="rounded bg-surface-2 p-2 text-[12px]">
                    <ul aria-label="Equations" className="font-mono">
                      {tpl.equations.map((eq) => (
                        <li key={eq}>{eq}</li>
                      ))}
                    </ul>
                    <p className="mt-1 text-ink-3">Structural assumptions:</p>
                    <ul className="list-disc pl-4 text-ink-2">
                      {tpl.structural_assumptions.map((a) => (
                        <li key={a}>{a}</li>
                      ))}
                    </ul>
                  </div>
                )}
                <div className="grid grid-cols-2 gap-2">
                  <Field label="Model time unit">
                    <select aria-label="Model time unit" className={selectCls} value={timeUnit} onChange={(e) => (setTimeUnit(e.target.value), setParams({}))}>
                      {TIME_UNITS.map((u) => (
                        <option key={u}>{u}</option>
                      ))}
                    </select>
                  </Field>
                  <Field label="State unit">
                    <input aria-label="State unit" className={selectCls} value={stateUnit} maxLength={40} onChange={(e) => (setStateUnit(e.target.value), setParams({}))} />
                  </Field>
                </div>
                <Tabs<Mode>
                  label="Mode"
                  active={mode}
                  onChange={(m) => (setMode(m), setParams({}), setReview(false))}
                  tabs={[
                    { id: "simulate", label: "Simulate (no data)" },
                    { id: "fit", label: "Calibrate to data" },
                  ]}
                />
                <table className="w-full text-[12px]" aria-label="Parameters">
                  <thead>
                    <tr className="text-left text-ink-3">
                      <th scope="col">parameter</th>
                      <th scope="col">value</th>
                      <th scope="col">unit</th>
                      {mode === "fit" && <th scope="col">fit</th>}
                    </tr>
                  </thead>
                  <tbody>
                    {pdefs.map((d) => {
                      const p = pv(d.name, d.dimension);
                      return (
                        <tr key={d.name} title={d.description}>
                          <th scope="row" className="pr-2 text-left font-mono font-normal">
                            {d.name}
                          </th>
                          <td className="pr-1">
                            <input aria-label={`${d.name} value`} type="number" step="any" className="h-7 w-24 rounded border border-line-strong bg-surface px-1" value={p.value} onChange={(e) => setP(d.name, d.dimension, { value: e.target.value })} />
                          </td>
                          <td className="pr-1">
                            <input aria-label={`${d.name} unit`} className="h-7 w-28 rounded border border-line-strong bg-surface px-1" value={p.unit} onChange={(e) => setP(d.name, d.dimension, { unit: e.target.value })} />
                          </td>
                          {mode === "fit" && (
                            <td>
                              <input aria-label={`fit ${d.name}`} type="checkbox" checked={p.fit} onChange={(e) => setP(d.name, d.dimension, { fit: e.target.checked })} />
                            </td>
                          )}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                <p className="text-[11px] text-ink-3">Units are checked: rates as 1/&lt;time&gt;, levels in the state unit, flows as state/&lt;time&gt;. Values are converted to the model time unit; wrong dimensions are refused.</p>
                <div className="grid grid-cols-2 gap-2">
                  <Field label="Solver">
                    <select aria-label="Solver" className={selectCls} value={method} onChange={(e) => setMethod(e.target.value)}>
                      {["LSODA", "RK45", "Radau", "BDF"].map((m) => (
                        <option key={m}>{m}</option>
                      ))}
                    </select>
                  </Field>
                  <Field label="Relative tolerance">
                    <input aria-label="Relative tolerance" className={selectCls} value={rtol} onChange={(e) => setRtol(e.target.value)} />
                  </Field>
                </div>
              </div>
            </Panel>
            {mode === "simulate" ? (
              <Panel title="Simulate">
                <div className="grid grid-cols-2 gap-2">
                  <Field label={`Initial state (${stateUnit})`}>
                    <input aria-label="Initial state" type="number" className={selectCls} value={initial} onChange={(e) => setInitial(e.target.value)} />
                  </Field>
                  <Field label={`Horizon (${timeUnit})`}>
                    <input aria-label="Horizon" type="number" className={selectCls} value={horizon} onChange={(e) => setHorizon(e.target.value)} />
                  </Field>
                  {tpl?.driver && (
                    <Field label={`Constant ${tpl.driver} (${stateUnit}/${timeUnit})`}>
                      <input aria-label="Constant demand" type="number" className={selectCls} value={demand} onChange={(e) => setDemand(e.target.value)} />
                    </Field>
                  )}
                </div>
                <div className="mt-3">
                  <Button variant="primary" onClick={runSim}>
                    Simulate
                  </Button>
                </div>
              </Panel>
            ) : items.length === 0 ? (
              <EmptyState title="No datasets yet">Import observations to calibrate a model.</EmptyState>
            ) : (
              <Panel title="Calibrate to observations">
                <div className="space-y-2">
                  <Field label="Dataset (latest version)">
                    <select aria-label="Dataset" className={selectCls} value={dataset?.id ?? ""} onChange={(e) => (setDatasetId(e.target.value), setReview(false))}>
                      {items.map((d) => (
                        <option key={d.id} value={d.id}>
                          {d.name}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <div className="grid grid-cols-2 gap-2">
                    <Field label="Time column">
                      <select aria-label="Time column" className={selectCls} value={timeCol} onChange={(e) => (setTimeCol(e.target.value), setReview(false))}>
                        <option value="">…</option>
                        {columns.filter((c) => ["integer", "float", "decimal", "date", "timestamp", "timestamp_tz"].includes(c.logical_type)).map((c) => (
                          <option key={c.name}>{c.name}</option>
                        ))}
                      </select>
                    </Field>
                    <Field label="Observed state">
                      <select aria-label="Observed state" className={selectCls} value={stateCol} onChange={(e) => (setStateCol(e.target.value), setReview(false))}>
                        <option value="">…</option>
                        {numericCols.map((c) => (
                          <option key={c.name}>{c.name}</option>
                        ))}
                      </select>
                    </Field>
                    {tpl?.driver && (
                      <Field label={`${tpl.driver} column`}>
                        <select aria-label="Driver column" className={selectCls} value={driverCol} onChange={(e) => setDriverCol(e.target.value)}>
                          <option value="">…</option>
                          {numericCols.map((c) => (
                            <option key={c.name}>{c.name}</option>
                          ))}
                        </select>
                      </Field>
                    )}
                    <Field label="Holdout (latest share)">
                      <input aria-label="Holdout fraction" type="number" step="0.05" min={0} max={0.5} className={selectCls} value={holdout} onChange={(e) => setHoldout(e.target.value)} />
                    </Field>
                  </div>
                  <label className="flex items-center gap-2 text-[12px]">
                    <input type="checkbox" checked={fitInitial} onChange={(e) => setFitInitial(e.target.checked)} />
                    Estimate the initial state (otherwise the first observation is used as a fixed value)
                  </label>
                  <Button variant="primary" disabled={!timeCol || !stateCol || (Boolean(tpl?.driver) && !driverCol)} onClick={() => setReview(true)}>
                    Review
                  </Button>
                  {review && (
                    <div className="space-y-2">
                      <ScrollArea as="pre" label="Calibration configuration" className="max-h-56 overflow-auto rounded bg-surface-2 p-2 text-[11px]">{JSON.stringify(fitConfig, null, 2)}</ScrollArea>
                      <Button variant="primary" disabled={jobActive} onClick={runFit}>
                        Calibrate
                      </Button>
                    </div>
                  )}
                  {error != null && <ErrorNotice error={error} />}
                  {job.data && (
                    <p className="flex items-center gap-2 text-[12px]">
                      <StateBadge state={job.data.state} />
                      {job.data.state === "failed" && <span className="text-danger">{job.data.error_message}</span>}
                    </p>
                  )}
                </div>
              </Panel>
            )}
            <Panel title="Calibration history" bodyClassName="p-0">
              {mechHistory.length === 0 ? (
                <p className="p-4 text-[13px] text-ink-3">No calibrations yet.</p>
              ) : (
                <ul aria-label="Calibration history" className="divide-y divide-line">
                  {mechHistory.map((h) => (
                    <li key={h.id}>
                      <button type="button" onClick={() => setHistoryId(h.id)} className={`w-full px-4 py-2 text-left text-[12px] hover:bg-surface-2 ${shownId === h.id ? "bg-accent-soft/40" : ""}`}>
                        <span className="block font-medium text-ink">{h.title}</span>
                        <span className="flex gap-2 text-ink-3">
                          <Tag tone={h.status === "succeeded" ? "neutral" : "warn"}>{h.status.replaceAll("_", " ")}</Tag> {formatDateTime(h.created_at)}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </Panel>
          </div>
          <div className="space-y-4">
            {mode === "simulate" && (
              <Panel title="Simulation">
                {simError != null && <ErrorNotice error={simError} />}
                {sim ? (
                  <div className="space-y-2">
                    <SimChart sim={sim} />
                    <p className="text-[12px] text-ink-2">
                      Solver {String(sim.solver.method)} (rtol {String(sim.solver.rtol)}), {String(sim.solver.nfev)} evaluations.{" "}
                      {sim.max_abs_error_vs_analytic != null ? (
                        <span>
                          Maximum difference from the analytic solution: <strong>{formatNumber(sim.max_abs_error_vs_analytic, 3)}</strong> {sim.state_unit}.
                        </span>
                      ) : (
                        "No analytic solution for this template."
                      )}
                    </p>
                    <p className="text-[11px] text-ink-3">Parameters in model units: {Object.entries(sim.parameters_model_units).map(([k, v]) => `${k} = ${formatNumber(v, 5)}`).join(", ")}.</p>
                  </div>
                ) : (
                  <p className="text-[12px] text-ink-3">Set parameters and press Simulate.</p>
                )}
              </Panel>
            )}
            {mode === "fit" && (result.isLoading && shownId ? <Loading /> : result.error ? <ErrorNotice error={result.error} /> : result.data ? <ResultView result={result.data} projectId={projectId} /> : null)}
          </div>
        </div>
      )}
    </div>
  );
}
