"use client";

// One decision model: its current revision (constraints and limits editable as a new
// revision), the four run types, and the run history. Every run is solved by the runner on
// a pinned revision; changing a limit here changes the result only through the solver.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { RunView } from "@/components/decisions/run-view";
import { Button, ErrorNotice, Loading, Panel, StateBadge, Tabs, Tag } from "@/components/ui";
import { type DecisionModelOut, type DecisionRunOut, type DecisionRunSummary, type Job, TERMINAL_JOB_STATES, apiGet, apiPost } from "@/lib/api/client";
import { useJob } from "@/lib/api/hooks";
import { formatDateTime, formatNumber } from "@/lib/format";

type Kind = "solve" | "sweep" | "scenarios" | "monte_carlo";
const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const DISTS = ["normal", "uniform", "triangular", "lognormal"] as const;

export function ModelPanel({ model, onRuns }: { model: DecisionModelOut; onRuns: (runs: DecisionRunSummary[]) => void }) {
  const qc = useQueryClient();
  const spec = model.spec;
  const cons = spec.constraints ?? [];
  const [rhs, setRhs] = useState<Record<string, string>>(Object.fromEntries(cons.map((c) => [c.name, String(c.rhs)])));
  const [note, setNote] = useState("");
  const [kind, setKind] = useState<Kind>("solve");
  const [label, setLabel] = useState("");
  const [axis, setAxis] = useState(cons[0]?.name ?? "");
  const [values, setValues] = useState("");
  const [scName, setScName] = useState("");
  const [scCon, setScCon] = useState(cons[0]?.name ?? "");
  const [scValue, setScValue] = useState("");
  const [mcVar, setMcVar] = useState(spec.variables[0]?.name ?? "");
  const [mcTarget, setMcTarget] = useState<"objective_coef" | "rhs">("objective_coef");
  const [mcCon, setMcCon] = useState(cons[0]?.name ?? "");
  const [dist, setDist] = useState<(typeof DISTS)[number]>("normal");
  const [p1, setP1] = useState("");
  const [p2, setP2] = useState("");
  const [p3, setP3] = useState("");
  const [samples, setSamples] = useState("10000");
  const [seed, setSeed] = useState("42");
  const [jobId, setJobId] = useState<string | null>(null);
  const [shownRun, setShownRun] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const job = useJob(jobId);
  const runs = useQuery({ queryKey: ["decision-runs", model.id], queryFn: ({ signal }) => apiGet<DecisionRunSummary[]>(`/decision-models/${model.id}/runs`, { signal }) });
  const finished = job.data?.state === "succeeded" ? String((job.data.result as Record<string, unknown> | null)?.decision_run_id ?? "") || null : null;
  const runId = shownRun ?? finished ?? runs.data?.[0]?.id ?? null;
  const run = useQuery({ queryKey: ["decision-run", runId ?? "none"], enabled: Boolean(runId), staleTime: Infinity, queryFn: ({ signal }) => apiGet<DecisionRunOut>(`/decision-runs/${runId}`, { signal }) });
  const active = Boolean(jobId) && !(job.data && TERMINAL_JOB_STATES.has(job.data.state));
  useEffect(() => {
    if (finished) {
      void qc.invalidateQueries({ queryKey: ["decision-runs", model.id] });
    }
  }, [finished, qc, model.id]);
  useEffect(() => onRuns(runs.data ?? []), [runs.data, onRuns]);

  const dirty = cons.some((c) => rhs[c.name] !== undefined && Number(rhs[c.name]) !== c.rhs);
  const act = async (fn: () => Promise<void>) => {
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e);
    }
  };
  const saveRevision = () =>
    act(async () => {
      const next = { ...spec, constraints: cons.map((c) => ({ ...c, rhs: Number(rhs[c.name] ?? c.rhs) })) };
      await apiPost(`/decision-models/${model.id}/revisions`, { base_revision: model.current_revision, spec: next, note });
      setNote("");
      await qc.invalidateQueries({ queryKey: ["decision-model", model.id] });
      await qc.invalidateQueries({ queryKey: ["decision-models"] });
    });
  const distribution = () => {
    const [a, b, c] = [Number(p1), Number(p2), Number(p3)];
    if (dist === "normal") return { kind: dist, mean: a, sd: b };
    if (dist === "uniform") return { kind: dist, low: a, high: b };
    if (dist === "lognormal") return { kind: dist, mu_log: a, sigma_log: b };
    return { kind: dist, low: a, mode: b, high: c };
  };
  const config = (): Record<string, unknown> => {
    if (kind === "solve") return { kind };
    if (kind === "sweep") return { kind, sweep: { axis: { target: "rhs", constraint: axis, value: 0 }, values: values.split(",").map((v) => Number(v.trim())).filter((v) => Number.isFinite(v)) } };
    if (kind === "scenarios") return { kind, scenarios: [{ name: scName || "scenario", changes: [{ target: "rhs", constraint: scCon, value: Number(scValue) }] }] };
    const target = mcTarget === "rhs" ? { target: "rhs", constraint: mcCon, value: 0 } : { target: "objective_coef", variable: mcVar, value: 0 };
    return { kind, monte_carlo: { samples: Number(samples), seed: Number(seed), inputs: [{ name: mcTarget === "rhs" ? mcCon : `${mcVar}_coef`, target, distribution: distribution() }] } };
  };
  const start = () =>
    act(async () => {
      const j = await apiPost<Job>(`/decision-models/${model.id}/runs`, { config: config(), label: label || undefined });
      setShownRun(null); // show the new run when it finishes
      setJobId(j.id);
    });
  const setters = [setP1, setP2, setP3];
  const params = [p1, p2, p3];
  const names = { normal: ["mean", "sd"], uniform: ["low", "high"], lognormal: ["mean of log", "sd of log"], triangular: ["low", "mode", "high"] }[dist];

  return (
    <div className="space-y-4">
      <Panel title={`${model.name} — revision ${model.current_revision}`}>
        <div className="space-y-2 text-[13px]">
          <p>
            {spec.objective.sense === "max" ? "Maximise" : "Minimise"} {spec.objective.description || "the objective"}
            {spec.objective.unit ? ` (${spec.objective.unit})` : ""} over {spec.variables.length} decision variables.
          </p>
          <table className="text-[12px]" aria-label="Model limits">
            <thead className="text-left text-ink-3">
              <tr>
                <th scope="col" className="pr-4">
                  constraint
                </th>
                <th scope="col" className="pr-4">
                  expression
                </th>
                <th scope="col">limit</th>
              </tr>
            </thead>
            <tbody>
              {cons.map((c) => (
                <tr key={c.name} className="border-t border-line">
                  <th scope="row" className="pr-4 text-left font-normal">
                    {c.description || c.name}
                  </th>
                  <td className="pr-4 text-ink-3">
                    {Object.entries(c.terms)
                      .slice(0, 6)
                      .map(([v, k]) => `${formatNumber(k, 4)}·${v}`)
                      .join(" + ")}
                    {Object.keys(c.terms).length > 6 ? " + …" : ""} {c.op}
                  </td>
                  <td className="py-0.5">
                    <input aria-label={`Limit of ${c.name}`} type="number" className="h-7 w-28 rounded border border-line-strong bg-surface px-1" value={rhs[c.name] ?? String(c.rhs)} onChange={(e) => setRhs({ ...rhs, [c.name]: e.target.value })} /> {c.unit}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {(spec.assumptions ?? []).length > 0 && (
            <ul className="list-disc pl-5 text-[12px] text-ink-2">
              {(spec.assumptions ?? []).map((a) => (
                <li key={a}>{a}</li>
              ))}
            </ul>
          )}
          <div className="flex gap-2">
            <input aria-label="Revision note" placeholder="Why change the limits? (optional)" className={cls} value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} />
            <Button variant="primary" className="shrink-0" disabled={!dirty} onClick={() => void saveRevision()}>
              Save as revision {model.current_revision + 1}
            </Button>
          </div>
          <p className="text-[11px] text-ink-3">Earlier revisions are kept unchanged; every run records the revision and its hash.</p>
        </div>
      </Panel>

      <Panel title="Run">
        <div className="space-y-3 text-[13px]">
          <Tabs<Kind>
            label="Run type"
            active={kind}
            onChange={setKind}
            tabs={[
              { id: "solve", label: "Solve" },
              { id: "sweep", label: "Sweep a limit" },
              { id: "scenarios", label: "Scenario" },
              { id: "monte_carlo", label: "Uncertainty" },
            ]}
          />
          {kind === "sweep" && (
            <div className="grid gap-2 sm:grid-cols-2">
              <label>
                Limit to vary
                <select aria-label="Sweep constraint" className={cls} value={axis} onChange={(e) => setAxis(e.target.value)}>
                  {cons.map((c) => (
                    <option key={c.name} value={c.name}>
                      {c.description || c.name}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Values (comma-separated)
                <input aria-label="Sweep values" className={cls} placeholder="0, 10, 20, 40" value={values} onChange={(e) => setValues(e.target.value)} />
              </label>
            </div>
          )}
          {kind === "scenarios" && (
            <div className="grid gap-2 sm:grid-cols-3">
              <input aria-label="Scenario name" placeholder="Scenario name" className={cls} value={scName} onChange={(e) => setScName(e.target.value)} />
              <select aria-label="Scenario constraint" className={cls} value={scCon} onChange={(e) => setScCon(e.target.value)}>
                {cons.map((c) => (
                  <option key={c.name} value={c.name}>
                    {c.description || c.name}
                  </option>
                ))}
              </select>
              <input aria-label="Scenario limit" type="number" placeholder="New limit" className={cls} value={scValue} onChange={(e) => setScValue(e.target.value)} />
              <p className="text-[11px] text-ink-3 sm:col-span-3">Compared with the base model in one run; each is solved separately.</p>
            </div>
          )}
          {kind === "monte_carlo" && (
            <div className="space-y-2">
              <div className="grid gap-2 sm:grid-cols-3">
                <select aria-label="Uncertain number" className={cls} value={mcTarget} onChange={(e) => setMcTarget(e.target.value as "objective_coef" | "rhs")}>
                  <option value="objective_coef">A value per unit (objective)</option>
                  <option value="rhs">A limit (constraint)</option>
                </select>
                {mcTarget === "rhs" ? (
                  <select aria-label="Uncertain constraint" className={cls} value={mcCon} onChange={(e) => setMcCon(e.target.value)}>
                    {cons.map((c) => (
                      <option key={c.name} value={c.name}>
                        {c.description || c.name}
                      </option>
                    ))}
                  </select>
                ) : (
                  <select aria-label="Uncertain variable" className={cls} value={mcVar} onChange={(e) => setMcVar(e.target.value)}>
                    {spec.variables.map((v) => (
                      <option key={v.name} value={v.name}>
                        {v.description || v.name}
                      </option>
                    ))}
                  </select>
                )}
                <select aria-label="Distribution" className={cls} value={dist} onChange={(e) => setDist(e.target.value as (typeof DISTS)[number])}>
                  {DISTS.map((d) => (
                    <option key={d}>{d}</option>
                  ))}
                </select>
              </div>
              <div className="grid grid-cols-5 gap-2">
                {names.map((nm, i) => (
                  <label key={nm} className="text-[12px]">
                    {nm}
                    <input aria-label={`Distribution ${nm}`} type="number" className={cls} value={params[i] ?? ""} onChange={(e) => setters[i]?.(e.target.value)} />
                  </label>
                ))}
                <label className="text-[12px]">
                  draws
                  <input aria-label="Draws" type="number" className={cls} value={samples} onChange={(e) => setSamples(e.target.value)} />
                </label>
                <label className="text-[12px]">
                  seed
                  <input aria-label="Seed" type="number" className={cls} value={seed} onChange={(e) => setSeed(e.target.value)} />
                </label>
              </div>
              <p className="text-[11px] text-ink-3">The decision stays fixed at the base optimum and is evaluated for each draw. Several uncertain numbers and correlations can be set through the API or CLI.</p>
            </div>
          )}
          <div className="flex items-center gap-2">
            <input aria-label="Run label" placeholder="Label (optional)" className={cls} value={label} maxLength={120} onChange={(e) => setLabel(e.target.value)} />
            <Button variant="primary" className="shrink-0" disabled={active} onClick={() => void start()}>
              Run
            </Button>
            {job.data && <StateBadge state={job.data.state} />}
          </div>
          {job.data?.state === "failed" && <p className="text-danger">{job.data.error_message}</p>}
          {error != null && <ErrorNotice error={error} />}
        </div>
      </Panel>

      {run.isLoading && runId ? <Loading /> : run.data ? <RunView run={run.data} objectiveUnit={spec.objective.unit} /> : null}

      <Panel title="Run history" bodyClassName="p-0">
        {(runs.data ?? []).length === 0 ? (
          <p className="p-4 text-[13px] text-ink-3">No runs yet.</p>
        ) : (
          <ul aria-label="Run history" className="divide-y divide-line">
            {(runs.data ?? []).map((r) => (
              <li key={r.id}>
                <button type="button" onClick={() => setShownRun(r.id)} className={`flex w-full flex-wrap items-center gap-2 px-4 py-2 text-left text-[12px] hover:bg-surface-2 ${runId === r.id ? "bg-accent-soft/40" : ""}`}>
                  <span className="font-medium text-ink">{r.label}</span>
                  <Tag>{r.kind.replace("_", " ")}</Tag>
                  <span className="text-ink-3">
                    rev {r.revision} · {r.status.replaceAll("_", " ")}
                    {typeof r.summary.objective === "number" ? ` · ${formatNumber(r.summary.objective, 6)}` : ""} · {formatDateTime(r.created_at)}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </div>
  );
}
