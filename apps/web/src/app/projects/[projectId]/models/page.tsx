"use client";

// Models: guided training (task, target, typed features, split strategy, candidates, seed),
// an explicit review of the exact configuration before anything runs, background training,
// the model registry and held-out evaluation, model cards and scoring of new data.
import { useParams } from "next/navigation";
import { useState } from "react";

import { ModelView } from "@/components/models/model-view";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, ScrollArea, StateBadge, Tag } from "@/components/ui";
import { type Job, TERMINAL_JOB_STATES, apiPost } from "@/lib/api/client";
import { useDatasets, useJob, useModel, useModelTypes, useModels, useProject } from "@/lib/api/hooks";
import { formatDateTime, formatNumber } from "@/lib/format";

type Task = "regression" | "classification" | "clustering" | "forecast";
const NUMERIC = new Set(["integer", "float", "decimal"]);
const TEMPORAL = new Set(["date", "timestamp", "timestamp_tz"]);
const selectCls = "mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const inputCls = "mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label className="block text-[13px]">
      <span className="text-[12px] text-ink-2">{label}</span>
      {children}
      {hint && <span className="mt-0.5 block text-[11px] text-ink-3">{hint}</span>}
    </label>
  );
}

export default function ModelsPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const types = useModelTypes();
  const models = useModels(projectId);
  const [datasetId, setDatasetId] = useState("");
  const [task, setTask] = useState<Task>("regression");
  const [name, setName] = useState("");
  const [target, setTarget] = useState("");
  const [features, setFeatures] = useState<string[]>([]);
  const [categorical, setCategorical] = useState<string[]>([]);
  const [candidates, setCandidates] = useState<string[] | null>(null);
  const [strategy, setStrategy] = useState("random");
  const [groupCol, setGroupCol] = useState("");
  const [timeCol, setTimeCol] = useState("");
  const [testFraction, setTestFraction] = useState("0.2");
  const [folds, setFolds] = useState("5");
  const [seed, setSeed] = useState("42");
  const [tuning, setTuning] = useState("none");
  const [positive, setPositive] = useState("");
  const [k, setK] = useState("");
  const [horizon, setHorizon] = useState("12");
  const [origins, setOrigins] = useState("5");
  const [frequency, setFrequency] = useState("auto");
  const [aggregation, setAggregation] = useState("none");
  const [fcModels, setFcModels] = useState<string[]>(["naive", "seasonal_naive", "ets"]);
  const [review, setReview] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const job = useJob(jobId);
  const jobActive = Boolean(jobId) && !(job.data && TERMINAL_JOB_STATES.has(job.data.state));
  const trainedId = job.data?.state === "succeeded" ? String((job.data.result as Record<string, unknown> | null)?.model_version_id ?? "") || null : null;
  const shownId = selectedId ?? trainedId;
  const model = useModel(shownId);

  const items = datasets.data?.items ?? [];
  const dataset = items.find((d) => d.id === datasetId) ?? items[0];
  const columns = dataset?.latest_version?.dataset_schema.columns ?? [];
  const taskTypes = (types.data ?? []).filter((t) => t.task === task);
  const chosen = candidates ?? taskTypes.filter((t) => t.default).map((t) => t.id);

  const config = (() => {
    const feats = features.map((c) => ({ column: c, kind: categorical.includes(c) ? "categorical" : "auto" }));
    const base: Record<string, unknown> = name ? { name } : {};
    if (task === "forecast") {
      return { ...base, task, time_column: timeCol, value_column: target, horizon: Number(horizon), frequency, aggregation, models: fcModels, backtest: { origins: Number(origins) } };
    }
    if (task === "clustering") return { ...base, task, features: feats, ...(k ? { k: Number(k) } : {}), seed: Number(seed) };
    const split: Record<string, unknown> = { strategy, test_fraction: Number(testFraction), cv_folds: Number(folds), seed: Number(seed) };
    if (strategy === "group") split.group_column = groupCol;
    if (strategy === "time") split.time_column = timeCol;
    return { ...base, task, target, features: feats, models: chosen, split, tuning, ...(task === "classification" && positive ? { positive_class: positive } : {}) };
  })();

  const ready =
    Boolean(dataset?.latest_version) &&
    (task === "forecast" ? Boolean(target && timeCol) : task === "clustering" ? features.length > 0 : Boolean(target) && features.length > 0) &&
    (strategy !== "group" || task !== "regression" && task !== "classification" || Boolean(groupCol)) &&
    (strategy !== "time" || task === "forecast" || task === "clustering" || Boolean(timeCol));

  const train = async () => {
    if (!dataset?.latest_version) return;
    setError(null);
    try {
      const j = await apiPost<Job>(`/dataset-versions/${dataset.latest_version.id}/model-trainings`, { config });
      setJobId(j.id);
      setSelectedId(null);
      setReview(false);
    } catch (e) {
      setError(e);
    }
  };

  const toggle = (list: string[], set: (v: string[]) => void, v: string, on: boolean) => set(on ? [...list, v] : list.filter((x) => x !== v));

  return (
    <div className="space-y-4">
      <PageHeader
        title="Models"
        subtitle="Train and evaluate predictive models on held-out data. Every model is compared with a baseline; nothing runs until you review the configuration."
        crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
      />
      {datasets.isLoading ? (
        <Loading />
      ) : items.length === 0 ? (
        <EmptyState title="No datasets yet">Import a dataset first.</EmptyState>
      ) : (
        <div className="grid gap-4 xl:grid-cols-[380px_1fr]">
          <div className="space-y-4">
            <Panel title="Train a model">
              <div className="space-y-3">
                <Field label="Dataset (latest version)">
                  <select aria-label="Dataset" className={selectCls} value={dataset?.id ?? ""} onChange={(e) => (setDatasetId(e.target.value), setFeatures([]), setTarget(""), setReview(false))}>
                    {items.map((d) => (
                      <option key={d.id} value={d.id}>
                        {d.name}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="Task">
                  <select aria-label="Task" className={selectCls} value={task} onChange={(e) => (setTask(e.target.value as Task), setCandidates(null), setReview(false), setStrategy("random"))}>
                    <option value="regression">Regression (numeric target)</option>
                    <option value="classification">Classification (class labels)</option>
                    <option value="clustering">Clustering (no target)</option>
                    <option value="forecast">Forecast (time series)</option>
                  </select>
                </Field>
                <Field label="Name (optional, for the model card)">
                  <input aria-label="Model name" className={inputCls} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
                </Field>
                {task !== "clustering" && (
                  <Field label={task === "forecast" ? "Value to forecast" : "Target"}>
                    <select aria-label="Target" className={selectCls} value={target} onChange={(e) => (setTarget(e.target.value), setFeatures(features.filter((f) => f !== e.target.value)), setReview(false))}>
                      <option value="">Choose…</option>
                      {columns
                        .filter((c) => (task === "classification" ? c.logical_type !== "float" && !TEMPORAL.has(c.logical_type) : NUMERIC.has(c.logical_type)))
                        .map((c) => (
                          <option key={c.name} value={c.name}>
                            {c.name} ({c.logical_type})
                          </option>
                        ))}
                    </select>
                  </Field>
                )}
                {(task === "forecast" || strategy === "time") && (
                  <Field label="Time column">
                    <select aria-label="Time column" className={selectCls} value={timeCol} onChange={(e) => (setTimeCol(e.target.value), setReview(false))}>
                      <option value="">Choose…</option>
                      {columns
                        .filter((c) => TEMPORAL.has(c.logical_type) || (task !== "forecast" && NUMERIC.has(c.logical_type)))
                        .map((c) => (
                          <option key={c.name} value={c.name}>
                            {c.name}
                          </option>
                        ))}
                    </select>
                  </Field>
                )}
                {task !== "forecast" && (
                  <fieldset>
                    <legend className="text-[12px] text-ink-2">Features (tick “cat.” to treat numeric codes as categories)</legend>
                    <div className="mt-1 max-h-48 space-y-0.5 overflow-auto rounded border border-line p-2">
                      {columns
                        .filter((c) => c.name !== target && c.name !== timeCol && c.name !== groupCol)
                        .map((c) => (
                          <div key={c.name} className="flex items-center justify-between gap-2 text-[12px]">
                            <label className="flex items-center gap-1.5">
                              <input type="checkbox" disabled={TEMPORAL.has(c.logical_type)} checked={features.includes(c.name)} onChange={(e) => (toggle(features, setFeatures, c.name, e.target.checked), setReview(false))} />
                              {c.name} <span className="text-ink-3">{c.logical_type}</span>
                            </label>
                            {NUMERIC.has(c.logical_type) && features.includes(c.name) && (
                              <label className="flex items-center gap-1 text-ink-3">
                                <input type="checkbox" checked={categorical.includes(c.name)} onChange={(e) => toggle(categorical, setCategorical, c.name, e.target.checked)} />
                                cat.
                              </label>
                            )}
                          </div>
                        ))}
                    </div>
                    <p className="mt-0.5 text-[11px] text-ink-3">Dates are not used directly; derive numeric features in a workflow. Identifier-like columns are excluded automatically and reported.</p>
                  </fieldset>
                )}
                {(task === "regression" || task === "classification") && (
                  <>
                    <div className="grid grid-cols-2 gap-2">
                      <Field label="Split strategy">
                        <select aria-label="Split strategy" className={selectCls} value={strategy} onChange={(e) => (setStrategy(e.target.value), setReview(false))}>
                          <option value="random">random</option>
                          {task === "classification" && <option value="stratified">stratified</option>}
                          <option value="group">group</option>
                          <option value="time">time</option>
                        </select>
                      </Field>
                      <Field label="Test fraction">
                        <input aria-label="Test fraction" type="number" min={0.1} max={0.5} step={0.05} className={inputCls} value={testFraction} onChange={(e) => setTestFraction(e.target.value)} />
                      </Field>
                      <Field label="CV folds (training)">
                        <input aria-label="CV folds" type="number" min={2} max={10} className={inputCls} value={folds} onChange={(e) => setFolds(e.target.value)} />
                      </Field>
                      <Field label="Seed">
                        <input aria-label="Seed" type="number" min={0} className={inputCls} value={seed} onChange={(e) => setSeed(e.target.value)} />
                      </Field>
                    </div>
                    {strategy === "group" && (
                      <Field label="Group column (no group in both train and test)">
                        <select aria-label="Group column" className={selectCls} value={groupCol} onChange={(e) => setGroupCol(e.target.value)}>
                          <option value="">Choose…</option>
                          {columns.filter((c) => c.name !== target).map((c) => (
                            <option key={c.name} value={c.name}>
                              {c.name}
                            </option>
                          ))}
                        </select>
                      </Field>
                    )}
                    {task === "classification" && (
                      <Field label="Positive class (binary only)" hint="Required unless labels are 0/1, false/true or no/yes. Axiom does not guess it.">
                        <input aria-label="Positive class" className={inputCls} value={positive} maxLength={200} onChange={(e) => setPositive(e.target.value)} />
                      </Field>
                    )}
                    <fieldset>
                      <legend className="text-[12px] text-ink-2">Candidate models (a baseline is always included)</legend>
                      <div className="mt-1 space-y-0.5">
                        {taskTypes.map((t) => (
                          <label key={t.id} className="flex items-start gap-1.5 text-[12px]" title={t.description}>
                            <input type="checkbox" disabled={t.baseline} checked={t.baseline || chosen.includes(t.id)} onChange={(e) => setCandidates(e.target.checked ? [...chosen, t.id] : chosen.filter((x) => x !== t.id))} />
                            <span>
                              {t.title} <span className="text-ink-3">— {t.description}</span>
                            </span>
                          </label>
                        ))}
                      </div>
                    </fieldset>
                    <Field label="Hyper-parameter tuning">
                      <select aria-label="Tuning" className={selectCls} value={tuning} onChange={(e) => setTuning(e.target.value)}>
                        <option value="none">none (defaults)</option>
                        <option value="grid">small grid, tuned by training CV</option>
                      </select>
                    </Field>
                  </>
                )}
                {task === "clustering" && (
                  <div className="grid grid-cols-2 gap-2">
                    <Field label="k (empty = choose 2–8 by silhouette)">
                      <input aria-label="Number of clusters" type="number" min={2} max={20} className={inputCls} value={k} onChange={(e) => setK(e.target.value)} />
                    </Field>
                    <Field label="Seed">
                      <input aria-label="Seed" type="number" min={0} className={inputCls} value={seed} onChange={(e) => setSeed(e.target.value)} />
                    </Field>
                  </div>
                )}
                {task === "forecast" && (
                  <>
                    <div className="grid grid-cols-2 gap-2">
                      <Field label="Horizon (periods)">
                        <input aria-label="Horizon" type="number" min={1} max={366} className={inputCls} value={horizon} onChange={(e) => setHorizon(e.target.value)} />
                      </Field>
                      <Field label="Backtest origins">
                        <input aria-label="Backtest origins" type="number" min={1} max={50} className={inputCls} value={origins} onChange={(e) => setOrigins(e.target.value)} />
                      </Field>
                      <Field label="Frequency">
                        <select aria-label="Frequency" className={selectCls} value={frequency} onChange={(e) => setFrequency(e.target.value)}>
                          {["auto", "hour", "day", "week", "month", "quarter", "year"].map((f) => (
                            <option key={f}>{f}</option>
                          ))}
                        </select>
                      </Field>
                      <Field label="Aggregate rows per period">
                        <select aria-label="Aggregation" className={selectCls} value={aggregation} onChange={(e) => setAggregation(e.target.value)}>
                          <option value="none">none (one row per period)</option>
                          <option value="sum">sum</option>
                          <option value="mean">mean</option>
                        </select>
                      </Field>
                    </div>
                    <fieldset>
                      <legend className="text-[12px] text-ink-2">Models (naive and seasonal naive baselines are always included)</legend>
                      {["ets", "arima"].map((m) => (
                        <label key={m} className="mr-3 inline-flex items-center gap-1 text-[12px]">
                          <input type="checkbox" checked={fcModels.includes(m)} onChange={(e) => toggle(fcModels, setFcModels, m, e.target.checked)} />
                          {m === "ets" ? "Exponential smoothing (ETS)" : "ARIMA(1,1,1)"}
                        </label>
                      ))}
                    </fieldset>
                  </>
                )}
                <Button variant="primary" disabled={!ready} onClick={() => setReview(true)}>
                  Review configuration
                </Button>
              </div>
            </Panel>
            {review && (
              <Panel title="Review before training">
                <div className="space-y-2 text-[12px]">
                  <p className="text-ink-2">
                    This exact configuration will run on <strong>{dataset?.name}</strong> v{dataset?.latest_version?.version_number}. Preprocessing is fitted on training rows only; the test set is used once, after selection.
                  </p>
                  <ScrollArea as="pre" label="Training configuration" className="max-h-64 overflow-auto rounded bg-surface-2 p-2 text-[11px]">{JSON.stringify(config, null, 2)}</ScrollArea>
                  <div className="flex gap-2">
                    <Button variant="primary" disabled={jobActive} onClick={train}>
                      Train
                    </Button>
                    <Button variant="ghost" onClick={() => setReview(false)}>
                      Edit
                    </Button>
                  </div>
                  {error != null && <ErrorNotice error={error} />}
                </div>
              </Panel>
            )}
            {job.data && (
              <Panel title="Training job">
                <div className="flex items-center gap-2 text-[13px]">
                  <StateBadge state={job.data.state} />
                  {job.data.state === "failed" && <span className="text-danger">{job.data.error_message}</span>}
                </div>
              </Panel>
            )}
            <Panel title="Model registry" bodyClassName="p-0">
              {(models.data?.items.length ?? 0) === 0 ? (
                <p className="p-4 text-[13px] text-ink-3">No models yet.</p>
              ) : (
                <ul className="divide-y divide-line">
                  {models.data?.items.map((m) => {
                    const sel = m.metrics.selected as Record<string, number | null> | undefined;
                    const base = m.metrics.baseline as Record<string, number | null> | null | undefined;
                    const pm = m.primary_metric ?? "";
                    return (
                      <li key={m.id}>
                        <button type="button" onClick={() => setSelectedId(m.id)} className={`w-full px-4 py-2 text-left text-[12px] hover:bg-surface-2 ${shownId === m.id ? "bg-accent-soft/40" : ""}`}>
                          <span className="block font-medium text-ink">{m.name}</span>
                          <span className="flex flex-wrap gap-2 text-ink-3">
                            <Tag>{m.task}</Tag> {m.algorithm} · {pm} {formatNumber(sel?.[pm] ?? null, 4)}
                            {base && ` (baseline ${formatNumber(base[pm] ?? null, 4)})`} · {formatDateTime(m.created_at)}
                          </span>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </Panel>
          </div>
          <div>
            {model.isLoading && shownId ? (
              <Loading />
            ) : model.error ? (
              <ErrorNotice error={model.error} />
            ) : model.data ? (
              <ModelView model={model.data} datasets={items} />
            ) : (
              <EmptyState title="No model selected">Train a model or choose one from the registry.</EmptyState>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
