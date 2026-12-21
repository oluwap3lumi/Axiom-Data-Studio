"use client";

// Causal workspace: the user authors the causal graph (DAG), assigns treatment/outcome,
// confirms each causal assumption explicitly, reviews the exact configuration, then runs
// identification + estimation in the runner. Not-identified graphs produce no estimate.
// Difference-in-differences uses explicit groups, periods and a treatment start.
import { useParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { DagView } from "@/components/causal/dag-view";
import { ResultView } from "@/components/lab/result-view";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, ScrollArea, StateBadge, Tabs, Tag } from "@/components/ui";
import { type Job, TERMINAL_JOB_STATES, apiPost } from "@/lib/api/client";
import { useAnalysisResult, useAnalysisResults, useDatasets, useJob, useProject, useStatMethods } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

type Mode = "dag" | "did";
type GNode = { name: string; observed: boolean };
type GEdge = { source: string; target: string };
const selectCls = "mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const inputCls = selectCls;

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label className="block text-[13px]">
      <span className="text-[12px] text-ink-2">{label}</span>
      {children}
      {hint && <span className="mt-0.5 block text-[11px] text-ink-3">{hint}</span>}
    </label>
  );
}

export default function CausalPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const methods = useStatMethods();
  const history = useAnalysisResults(projectId);
  const [mode, setMode] = useState<Mode>("dag");
  const [datasetId, setDatasetId] = useState("");
  const [nodes, setNodes] = useState<GNode[]>([]);
  const [edges, setEdges] = useState<GEdge[]>([]);
  const [latentName, setLatentName] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [treatment, setTreatment] = useState("");
  const [treatedValue, setTreatedValue] = useState("");
  const [controlValue, setControlValue] = useState("");
  const [outcome, setOutcome] = useState("");
  const [estimator, setEstimator] = useState("regression");
  const [group, setGroup] = useState("");
  const [time, setTime] = useState("");
  const [postStart, setPostStart] = useState("");
  const [unit, setUnit] = useState("");
  const [confirmed, setConfirmed] = useState<string[]>([]);
  const [review, setReview] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const job = useJob(jobId);
  const jobActive = Boolean(jobId) && !(job.data && TERMINAL_JOB_STATES.has(job.data.state));
  const runResultId = job.data?.state === "succeeded" ? String((job.data.result as Record<string, unknown> | null)?.analysis_result_id ?? "") || null : null;
  const shownId = historyId ?? runResultId;
  const result = useAnalysisResult(shownId);
  const qc = useQueryClient();
  useEffect(() => {
    if (runResultId) void qc.invalidateQueries({ queryKey: ["analysis-results", projectId] });
  }, [runResultId, qc, projectId]);

  const items = datasets.data?.items ?? [];
  const dataset = items.find((d) => d.id === datasetId) ?? items[0];
  const columns = dataset?.latest_version?.dataset_schema.columns ?? [];
  const methodId = mode === "dag" ? "causal.ate" : "causal.did";
  const method = methods.data?.find((m) => m.id === methodId);
  const assumptions = method?.assumptions ?? [];
  const observed = nodes.filter((n) => n.observed).map((n) => n.name);
  const causalHistory = (history.data?.items ?? []).filter((h) => h.method_id.startsWith("causal."));

  const resetRun = () => {
    setReview(false);
    setError(null);
  };
  const toggleColumn = (name: string, on: boolean) => {
    resetRun();
    if (on) setNodes([...nodes, { name, observed: true }]);
    else {
      setNodes(nodes.filter((n) => n.name !== name));
      setEdges(edges.filter((e) => e.source !== name && e.target !== name));
    }
  };
  const addLatent = () => {
    const name = latentName.trim();
    if (!name || nodes.some((n) => n.name === name)) return;
    setNodes([...nodes, { name, observed: false }]);
    setLatentName("");
    resetRun();
  };
  const addEdge = () => {
    if (!from || !to || from === to || edges.some((e) => e.source === from && e.target === to)) return;
    setEdges([...edges, { source: from, target: to }]);
    resetRun();
  };

  const config =
    mode === "dag"
      ? { graph: { nodes, edges }, treatment, treated_value: treatedValue, control_value: controlValue, outcome, method: estimator, confirmed_assumptions: confirmed }
      : { outcome, group, treated_value: treatedValue, time, post_start: postStart, ...(unit ? { unit } : {}), confirmed_assumptions: confirmed };
  const allConfirmed = assumptions.length > 0 && assumptions.every((a) => confirmed.includes(a.id));
  const ready =
    Boolean(dataset?.latest_version) &&
    allConfirmed &&
    (mode === "dag" ? Boolean(treatment && outcome && treatedValue && controlValue && edges.length > 0) : Boolean(outcome && group && treatedValue && time && postStart));

  const run = async () => {
    if (!dataset?.latest_version) return;
    setError(null);
    try {
      const j = await apiPost<Job>(`/dataset-versions/${dataset.latest_version.id}/analysis-runs`, { method_id: methodId, config });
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
        title="Causal analysis"
        subtitle="You state the causal assumptions; Axiom checks whether they identify the effect and only then estimates it. Results are conditional on those assumptions."
        crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
      />
      {datasets.isLoading ? (
        <Loading />
      ) : items.length === 0 ? (
        <EmptyState title="No datasets yet">Import a dataset first.</EmptyState>
      ) : (
        <div className="grid gap-4 xl:grid-cols-[420px_1fr]">
          <div className="space-y-4">
            <Panel title="Design">
              <div className="space-y-3">
                <Field label="Dataset (latest version)">
                  <select aria-label="Dataset" className={selectCls} value={dataset?.id ?? ""} onChange={(e) => (setDatasetId(e.target.value), setNodes([]), setEdges([]), resetRun())}>
                    {items.map((d) => (
                      <option key={d.id} value={d.id}>
                        {d.name}
                      </option>
                    ))}
                  </select>
                </Field>
                <Tabs<Mode>
                  label="Causal design"
                  active={mode}
                  onChange={(m) => (setMode(m), setConfirmed([]), resetRun())}
                  tabs={[
                    { id: "dag", label: "Treatment effect (graph)" },
                    { id: "did", label: "Difference-in-differences" },
                  ]}
                />
                {mode === "dag" ? (
                  <>
                    <fieldset>
                      <legend className="text-[12px] text-ink-2">Variables in the graph (dataset columns)</legend>
                      <div className="mt-1 grid max-h-40 grid-cols-2 gap-x-2 overflow-auto rounded border border-line p-2">
                        {columns.map((c) => (
                          <label key={c.name} className="flex items-center gap-1.5 text-[12px]">
                            <input type="checkbox" checked={nodes.some((n) => n.name === c.name)} onChange={(e) => toggleColumn(c.name, e.target.checked)} />
                            {c.name}
                          </label>
                        ))}
                      </div>
                    </fieldset>
                    <div className="flex items-end gap-2">
                      <Field label="Unobserved (latent) variable">
                        <input aria-label="Latent variable name" className={inputCls} value={latentName} maxLength={128} onChange={(e) => setLatentName(e.target.value)} placeholder="e.g. motivation" />
                      </Field>
                      <Button onClick={addLatent} disabled={!latentName.trim()}>
                        Add
                      </Button>
                    </div>
                    <div className="grid grid-cols-[1fr_auto_1fr_auto] items-end gap-2">
                      <Field label="Cause">
                        <select aria-label="Edge cause" className={selectCls} value={from} onChange={(e) => setFrom(e.target.value)}>
                          <option value="">…</option>
                          {nodes.map((n) => (
                            <option key={n.name}>{n.name}</option>
                          ))}
                        </select>
                      </Field>
                      <span className="pb-2 text-ink-3">→</span>
                      <Field label="Effect">
                        <select aria-label="Edge effect" className={selectCls} value={to} onChange={(e) => setTo(e.target.value)}>
                          <option value="">…</option>
                          {nodes.map((n) => (
                            <option key={n.name}>{n.name}</option>
                          ))}
                        </select>
                      </Field>
                      <Button onClick={addEdge} disabled={!from || !to || from === to}>
                        Add arrow
                      </Button>
                    </div>
                    {edges.length > 0 && (
                      <ul aria-label="Arrows" className="space-y-0.5 text-[12px]">
                        {edges.map((e) => (
                          <li key={`${e.source}-${e.target}`} className="flex items-center justify-between">
                            <span>
                              {e.source} → {e.target}
                            </span>
                            <button type="button" className="text-ink-3 hover:text-danger" aria-label={`Remove arrow ${e.source} to ${e.target}`} onClick={() => (setEdges(edges.filter((x) => x !== e)), resetRun())}>
                              remove
                            </button>
                          </li>
                        ))}
                      </ul>
                    )}
                    <div className="grid grid-cols-2 gap-2">
                      <Field label="Treatment">
                        <select
                          aria-label="Treatment"
                          className={selectCls}
                          value={treatment}
                          onChange={(e) => {
                            setTreatment(e.target.value);
                            resetRun();
                            if (columns.find((c) => c.name === e.target.value)?.logical_type === "boolean") {
                              setTreatedValue("true");
                              setControlValue("false");
                            }
                          }}
                        >
                          <option value="">…</option>
                          {observed.map((n) => (
                            <option key={n}>{n}</option>
                          ))}
                        </select>
                      </Field>
                      <Field label="Outcome">
                        <select aria-label="Outcome" className={selectCls} value={outcome} onChange={(e) => (setOutcome(e.target.value), resetRun())}>
                          <option value="">…</option>
                          {observed.map((n) => (
                            <option key={n}>{n}</option>
                          ))}
                        </select>
                      </Field>
                      <Field label="Treated value" hint={treatment ? `Column type: ${columns.find((c) => c.name === treatment)?.logical_type ?? "latent"}` : undefined}>
                        <input aria-label="Treated value" className={inputCls} value={treatedValue} onChange={(e) => setTreatedValue(e.target.value)} />
                      </Field>
                      <Field label="Control value">
                        <input aria-label="Control value" className={inputCls} value={controlValue} onChange={(e) => setControlValue(e.target.value)} />
                      </Field>
                    </div>
                    <Field label="Estimator" hint="The adjustment set is chosen by the back-door criterion from your graph; mediators and colliders are never adjusted for.">
                      <select aria-label="Estimator" className={selectCls} value={estimator} onChange={(e) => setEstimator(e.target.value)}>
                        <option value="regression">Outcome regression with interactions (g-computation)</option>
                        <option value="ipw">Inverse probability weighting (bootstrap CI)</option>
                      </select>
                    </Field>
                  </>
                ) : (
                  <div className="grid grid-cols-2 gap-2">
                    {(
                      [
                        ["Outcome", outcome, setOutcome],
                        ["Group column", group, setGroup],
                        ["Time column", time, setTime],
                        ["Unit column (optional)", unit, setUnit],
                      ] as const
                    ).map(([label, value, set]) => (
                      <Field key={label} label={label}>
                        <select aria-label={label} className={selectCls} value={value} onChange={(e) => (set(e.target.value), resetRun())}>
                          <option value="">…</option>
                          {columns.map((c) => (
                            <option key={c.name}>{c.name}</option>
                          ))}
                        </select>
                      </Field>
                    ))}
                    <Field label="Treated group value">
                      <input aria-label="Treated group value" className={inputCls} value={treatedValue} onChange={(e) => setTreatedValue(e.target.value)} />
                    </Field>
                    <Field label="First post-treatment period" hint="ISO date or number">
                      <input aria-label="First post-treatment period" className={inputCls} value={postStart} onChange={(e) => setPostStart(e.target.value)} placeholder="2024-04-01" />
                    </Field>
                  </div>
                )}
              </div>
            </Panel>
            <Panel title="Causal assumptions — confirm each one">
              <fieldset className="space-y-2">
                <legend className="sr-only">Assumptions</legend>
                {assumptions.map((a) => (
                  <label key={a.id} className="flex items-start gap-2 text-[12px]">
                    <input type="checkbox" className="mt-0.5" checked={confirmed.includes(a.id)} onChange={(e) => (setConfirmed(e.target.checked ? [...confirmed, a.id] : confirmed.filter((x) => x !== a.id)), resetRun())} />
                    <span>
                      <strong>{a.id.replaceAll("_", " ")}</strong> — {a.statement}
                      {a.assessable && <span className="text-ink-3"> (Axiom reports a diagnostic; it cannot prove it.)</span>}
                    </span>
                  </label>
                ))}
                <p className="text-[11px] text-ink-3">These are your judgements about the world. The data cannot confirm them, and Axiom does not certify the graph.</p>
              </fieldset>
              <div className="mt-3">
                <Button variant="primary" disabled={!ready} onClick={() => setReview(true)}>
                  Review
                </Button>
              </div>
            </Panel>
            {review && (
              <Panel title="Review before running">
                <ScrollArea as="pre" label="Causal configuration" className="max-h-64 overflow-auto rounded bg-surface-2 p-2 text-[11px]">{JSON.stringify(config, null, 2)}</ScrollArea>
                <div className="mt-2 flex gap-2">
                  <Button variant="primary" disabled={jobActive} onClick={run}>
                    Identify and estimate
                  </Button>
                  <Button variant="ghost" onClick={() => setReview(false)}>
                    Edit
                  </Button>
                </div>
                {error != null && <ErrorNotice error={error} />}
              </Panel>
            )}
            {job.data && (
              <Panel title="Job">
                <div className="flex items-center gap-2 text-[13px]">
                  <StateBadge state={job.data.state} />
                  {job.data.state === "failed" && <span className="text-danger">{job.data.error_message}</span>}
                </div>
              </Panel>
            )}
            <Panel title="History" bodyClassName="p-0">
              {causalHistory.length === 0 ? (
                <p className="p-4 text-[13px] text-ink-3">No causal analyses yet.</p>
              ) : (
                <ul aria-label="Causal history" className="divide-y divide-line">
                  {causalHistory.map((h) => (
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
            {mode === "dag" && (
              <Panel title="Your causal graph">
                <DagView nodes={nodes} edges={edges} treatment={treatment} outcome={outcome} />
              </Panel>
            )}
            {result.isLoading && shownId ? <Loading /> : result.error ? <ErrorNotice error={result.error} /> : result.data ? <ResultView result={result.data} projectId={projectId} /> : null}
          </div>
        </div>
      )}
    </div>
  );
}
