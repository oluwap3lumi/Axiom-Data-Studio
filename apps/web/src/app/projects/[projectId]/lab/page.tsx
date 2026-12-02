"use client";

// Statistical Lab: guided method selection (deterministic advisor), direct method choice,
// explicit review of configuration and assumptions before anything runs, background
// execution, progressive-disclosure results, history, exports and conversion to workflows.
import { useParams } from "next/navigation";
import { useState } from "react";

import { PowerPanel } from "@/components/lab/power-panel";
import { ResultView } from "@/components/lab/result-view";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, StateBadge, Tabs, Tag } from "@/components/ui";
import { SchemaForm, type JsonSchema, withDefaults } from "@/components/workflow/schema-form";
import { type AdvisorResponse, type Job, type MethodInfo, type Recommendation, TERMINAL_JOB_STATES, apiPost } from "@/lib/api/client";
import { useAdvisorGoals, useAnalysisResult, useAnalysisResults, useDatasets, useJob, useProject, useStatMethods } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

type Mode = "guided" | "methods" | "power";
type Roles = { outcome?: string; outcome_scale?: string; group?: string; second?: string; time_column?: string; value?: string; predictors: string[] };
type Selected = { method: MethodInfo; config: Record<string, unknown>; rec?: Recommendation };

const ROLE_LABEL: Record<string, string> = {
  outcome: "Outcome / variable",
  group: "Groups / second categorical variable",
  second: "Second measurement / variable",
  time_column: "Date or time column",
  predictors: "Predictors",
  value: "Reference value",
};
const FAMILY_ORDER = ["descriptive", "diagnostic", "inferential"];
const selectCls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";

export default function LabPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const methods = useStatMethods();
  const goals = useAdvisorGoals();
  const [datasetId, setDatasetId] = useState("");
  const [mode, setMode] = useState<Mode>("guided");
  const [goal, setGoal] = useState("compare_groups");
  const [roles, setRoles] = useState<Roles>({ predictors: [] });
  const [advice, setAdvice] = useState<AdvisorResponse | null>(null);
  const [adviceError, setAdviceError] = useState<unknown>(null);
  const [selected, setSelected] = useState<Selected | null>(null);
  const [runError, setRunError] = useState<unknown>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const job = useJob(jobId);
  const jobActive = Boolean(jobId) && !(job.data && TERMINAL_JOB_STATES.has(job.data.state));
  const history = useAnalysisResults(projectId);
  const runResultId = job.data?.state === "succeeded" ? String((job.data.result as Record<string, unknown> | null)?.analysis_result_id ?? "") || null : null;
  const shownId = historyId ?? runResultId;
  const result = useAnalysisResult(shownId);

  const items = datasets.data?.items ?? [];
  const dataset = items.find((d) => d.id === datasetId) ?? items[0];
  const version = dataset?.latest_version ?? null;
  const columns = version?.dataset_schema.columns ?? [];
  const colNames = columns.map((c) => c.name);
  const goalInfo = goals.data?.find((g) => g.goal === goal);

  const reset = () => {
    setAdvice(null);
    setSelected(null);
    setRunError(null);
  };

  const getAdvice = async () => {
    if (!version) return;
    setAdviceError(null);
    setSelected(null);
    const body: Record<string, unknown> = { goal };
    for (const key of ["outcome", "group", "second", "time_column"] as const) if (roles[key]) body[key] = roles[key];
    if (roles.outcome_scale) body.outcome_scale = roles.outcome_scale;
    if (roles.predictors.length) body.predictors = roles.predictors;
    if (roles.value !== undefined && roles.value !== "") body.value = Number(roles.value);
    try {
      setAdvice(await apiPost<AdvisorResponse>(`/dataset-versions/${version.id}/advisor`, body));
    } catch (e) {
      setAdvice(null);
      setAdviceError(e);
    }
  };

  const review = (rec: Recommendation) => {
    const m = methods.data?.find((x) => x.id === rec.method_id);
    if (m) setSelected({ method: m, config: withDefaults(m.parameters_schema as JsonSchema, rec.config as Record<string, unknown>), rec });
  };

  const run = async () => {
    if (!version || !selected) return;
    setRunError(null);
    try {
      const j = await apiPost<Job>(`/dataset-versions/${version.id}/analysis-runs`, { method_id: selected.method.id, config: selected.config });
      setHistoryId(null);
      setJobId(j.id);
      void history.refetch();
    } catch (e) {
      setRunError(e);
    }
  };

  if (job.data?.state === "succeeded" && history.data && runResultId && !history.data.items.some((h) => h.id === runResultId) && !history.isFetching) {
    void history.refetch();
  }

  const roleList = (goalInfo?.roles ?? []).map((r) => ({ name: r.replace("?", ""), optional: r.endsWith("?") }));

  return (
    <>
      <PageHeader
        crumbs={[{ href: "/projects", label: "Projects" }, { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
        title="Statistical Lab"
        subtitle="Choose a question, review the recommended method, its configuration and assumptions, then run it on an immutable dataset version."
      />
      <div className="grid gap-5 xl:grid-cols-[300px_1fr]">
        <div className="space-y-4">
          <Panel title="Data">
            {datasets.isLoading && <Loading />}
            {items.length === 0 && !datasets.isLoading && <p className="text-[12px] text-ink-3">Import a dataset first.</p>}
            {items.length > 0 && (
              <>
                <label htmlFor="lab-dataset" className="mb-1 block text-[11px] font-semibold text-ink-2">
                  Dataset
                </label>
                <select
                  id="lab-dataset"
                  className={selectCls}
                  value={dataset?.id ?? ""}
                  onChange={(e) => {
                    setDatasetId(e.target.value);
                    setRoles({ predictors: [] });
                    reset();
                  }}
                >
                  {items.map((d) => (
                    <option key={d.id} value={d.id}>
                      {d.name}
                    </option>
                  ))}
                </select>
                {version && (
                  <p className="mt-1 text-[11px] text-ink-3">
                    Version {version.version_number} · {version.row_count.toLocaleString()} rows · {columns.length} columns
                  </p>
                )}
              </>
            )}
          </Panel>
          <Panel title="History" bodyClassName="p-2">
            {history.data?.items.length === 0 && <p className="p-2 text-[12px] text-ink-3">No analyses yet.</p>}
            <ul className="max-h-[480px] space-y-1 overflow-auto" aria-label="Analysis history">
              {history.data?.items.map((h) => (
                <li key={h.id}>
                  <button
                    type="button"
                    className={`w-full rounded px-2 py-1.5 text-left text-[12px] hover:bg-surface-2 ${shownId === h.id ? "bg-accent-soft" : ""}`}
                    onClick={() => {
                      setHistoryId(h.id);
                      setJobId(null);
                    }}
                  >
                    <span className="block truncate font-medium text-ink">{h.title}</span>
                    <span className="block text-[11px] text-ink-3">
                      {h.method_id} · {formatDateTime(h.created_at)}
                      {h.status === "assumption_warning" ? " · assumption warning" : ""}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </Panel>
        </div>

        <div className="space-y-4">
          <Tabs<Mode>
            label="Lab mode"
            active={mode}
            onChange={(m) => {
              setMode(m);
              reset();
            }}
            tabs={[
              { id: "guided", label: "Guided" },
              { id: "methods", label: "All methods" },
              { id: "power", label: "Power & sample size" },
            ]}
          />

          {mode === "power" && (
            <Panel title="Power and sample size">
              <PowerPanel />
            </Panel>
          )}

          {mode === "guided" && version && (
            <Panel title="1 · What do you want to find out?">
              <div className="grid gap-3 md:grid-cols-2">
                <div className="md:col-span-2">
                  <label htmlFor="lab-goal" className="mb-1 block text-[11px] font-semibold text-ink-2">
                    Goal
                  </label>
                  <select
                    id="lab-goal"
                    className={selectCls}
                    value={goal}
                    onChange={(e) => {
                      setGoal(e.target.value);
                      reset();
                    }}
                  >
                    {goals.data?.map((g) => (
                      <option key={g.goal} value={g.goal}>
                        {g.title}
                      </option>
                    ))}
                  </select>
                </div>
                {roleList.map(({ name, optional }) => {
                  const id = `lab-role-${name}`;
                  const label = `${ROLE_LABEL[name] ?? name}${optional ? " (optional)" : ""}`;
                  if (name === "predictors") {
                    return (
                      <fieldset key={name} className="md:col-span-2">
                        <legend className="mb-1 text-[11px] font-semibold text-ink-2">{label}</legend>
                        <div className="flex max-h-32 flex-wrap gap-x-3 gap-y-1 overflow-auto rounded border border-line p-2">
                          {colNames
                            .filter((c) => c !== roles.outcome)
                            .map((c) => (
                              <label key={c} className="inline-flex items-center gap-1 text-[12px]">
                                <input
                                  type="checkbox"
                                  checked={roles.predictors.includes(c)}
                                  onChange={(e) => setRoles({ ...roles, predictors: e.target.checked ? [...roles.predictors, c] : roles.predictors.filter((x) => x !== c) })}
                                />
                                {c}
                              </label>
                            ))}
                        </div>
                      </fieldset>
                    );
                  }
                  if (name === "value") {
                    return (
                      <div key={name}>
                        <label htmlFor={id} className="mb-1 block text-[11px] font-semibold text-ink-2">
                          {label}
                        </label>
                        <input id={id} type="number" step="any" className={selectCls} value={roles.value ?? ""} onChange={(e) => setRoles({ ...roles, value: e.target.value })} />
                      </div>
                    );
                  }
                  const key = name as "outcome" | "group" | "second" | "time_column";
                  return (
                    <div key={name}>
                      <label htmlFor={id} className="mb-1 block text-[11px] font-semibold text-ink-2">
                        {label}
                      </label>
                      <select id={id} className={selectCls} value={roles[key] ?? ""} onChange={(e) => setRoles({ ...roles, [key]: e.target.value || undefined })}>
                        <option value="">Choose column…</option>
                        {columns.map((c) => (
                          <option key={c.name} value={c.name}>
                            {c.name} ({c.logical_type}
                            {c.unit ? `, ${c.unit}` : ""})
                          </option>
                        ))}
                      </select>
                    </div>
                  );
                })}
                {roleList.some((r) => r.name === "outcome") && (
                  <div>
                    <label htmlFor="lab-scale" className="mb-1 block text-[11px] font-semibold text-ink-2">
                      Measurement scale of the outcome
                    </label>
                    <select id="lab-scale" className={selectCls} value={roles.outcome_scale ?? ""} onChange={(e) => setRoles({ ...roles, outcome_scale: e.target.value || undefined })}>
                      <option value="">default for its type</option>
                      <option value="nominal">nominal (categories)</option>
                      <option value="ordinal">ordinal (ordered categories, e.g. ratings)</option>
                      <option value="interval">interval</option>
                      <option value="ratio">ratio (true zero)</option>
                      <option value="binary">binary</option>
                    </select>
                  </div>
                )}
              </div>
              <div className="mt-3 flex items-center gap-3">
                <Button variant="primary" onClick={getAdvice}>
                  Recommend methods
                </Button>
                <span className="text-[11px] text-ink-3">Recommendations use documented rules; nothing runs yet.</span>
              </div>
              {adviceError !== null && <ErrorNotice error={adviceError} />}
            </Panel>
          )}

          {mode === "guided" && advice && (
            <Panel title="2 · Recommended methods">
              <ul className="space-y-3" aria-label="Recommendations">
                {advice.recommendations.map((r) => (
                  <li key={r.rank} className={`rounded-md border p-3 ${r.primary ? "border-accent" : "border-line"}`}>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <span className="text-[13px] font-semibold text-ink">{r.title}</span> {r.primary && <Tag tone="accent">recommended</Tag>}
                        <span className="ml-2 font-mono text-[11px] text-ink-3">{r.method_id}</span>
                      </div>
                      <Button onClick={() => review(r)} aria-label={`Review ${r.title}`}>
                        Review configuration
                      </Button>
                    </div>
                    <ul className="mt-1 list-disc pl-5 text-[12px] text-ink-2">
                      {r.rationale.map((s, i) => (
                        <li key={i}>{s}</li>
                      ))}
                    </ul>
                    {(r.check ?? []).length > 0 && <p className="mt-1 text-[11px] text-ink-3">Check in the result: {(r.check ?? []).join("; ")}</p>}
                    {(r.caveats ?? []).map((c, i) => (
                      <p key={i} className="mt-1 text-[11px] text-warn">
                        {c}
                      </p>
                    ))}
                  </li>
                ))}
              </ul>
              <ul className="mt-3 space-y-1 text-[11px] text-ink-3">
                {advice.notes.map((n, i) => (
                  <li key={i}>{n}</li>
                ))}
              </ul>
            </Panel>
          )}

          {mode === "methods" && (
            <Panel title="Methods">
              {methods.isLoading && <Loading />}
              <div className="grid gap-4 md:grid-cols-3">
                {FAMILY_ORDER.map((fam) => (
                  <section key={fam} aria-label={`${fam} methods`}>
                    <h3 className="mb-1 text-[12px] font-semibold capitalize text-ink-2">{fam}</h3>
                    <ul className="space-y-0.5">
                      {methods.data
                        ?.filter((m) => m.family === fam)
                        .map((m) => (
                          <li key={m.id}>
                            <button type="button" className={`w-full rounded px-2 py-1 text-left text-[12px] hover:bg-surface-2 ${selected?.method.id === m.id ? "bg-accent-soft" : ""}`} onClick={() => setSelected({ method: m, config: withDefaults(m.parameters_schema as JsonSchema, {}) })}>
                              {m.title}
                            </button>
                          </li>
                        ))}
                    </ul>
                  </section>
                ))}
              </div>
            </Panel>
          )}

          {selected && mode !== "power" && version && (
            <Panel title={`${mode === "guided" ? "3 · " : ""}Review and run: ${selected.method.title}`}>
              <p className="text-[12px] text-ink-2">{selected.method.purpose}</p>
              <div className="mt-2 grid gap-4 lg:grid-cols-[1fr_320px]">
                <div>
                  <SchemaForm schema={selected.method.parameters_schema as JsonSchema} value={selected.config} onChange={(v) => setSelected({ ...selected, config: v })} ctx={{ table: colNames }} formId="lab-config" />
                </div>
                <aside className="space-y-2 text-[12px]">
                  <div>
                    <h3 className="font-semibold text-ink-2">Assumptions</h3>
                    <ul className="list-disc pl-5 text-ink-2">
                      {selected.method.assumptions.map((a) => (
                        <li key={a.id}>
                          {a.statement}
                          {a.diagnostic ? <span className="text-ink-3"> (checked: {a.diagnostic})</span> : <span className="text-ink-3"> (not testable from data)</span>}
                        </li>
                      ))}
                    </ul>
                  </div>
                  <p className="text-ink-3">
                    <span className="font-semibold text-ink-2">Sample: </span>
                    {selected.method.sample_requirements}
                  </p>
                  <p className="text-ink-3">
                    <span className="font-semibold text-ink-2">Missing data: </span>
                    {selected.method.missing_policy}
                  </p>
                  {selected.method.limitations.length > 0 && (
                    <p className="text-ink-3">
                      <span className="font-semibold text-ink-2">Limitations: </span>
                      {selected.method.limitations.join(" ")}
                    </p>
                  )}
                </aside>
              </div>
              <div className="mt-3 flex items-center gap-3">
                <Button variant="primary" onClick={run} disabled={jobActive}>
                  Run analysis
                </Button>
                <span className="text-[11px] text-ink-3">Runs in an isolated background job on version {version.version_number}.</span>
                {job.data && <StateBadge state={job.data.state} />}
              </div>
              {runError !== null && <ErrorNotice error={runError} />}
              {job.data?.state === "failed" && <ErrorNotice error={new Error(`${job.data.error_code ?? "failed"}: ${job.data.error_message ?? ""}`)} />}
            </Panel>
          )}

          {mode === "guided" && !version && !datasets.isLoading && <EmptyState title="No dataset">Import a dataset to analyse it.</EmptyState>}

          {shownId && (result.isLoading ? <Loading label="Loading result…" /> : result.error ? <ErrorNotice error={result.error} /> : result.data ? <ResultView result={result.data} projectId={projectId} /> : null)}
        </div>
      </div>
    </>
  );
}
