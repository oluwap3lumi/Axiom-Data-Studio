"use client";

// Decision Lab: explicit optimisation models (from templates), solver runs on pinned
// revisions, sweeps, scenarios, uncertainty, and decision briefs with human approval.
import { useQuery } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useCallback, useState } from "react";

import { BriefPanel } from "@/components/decisions/brief-panel";
import { ModelPanel } from "@/components/decisions/model-panel";
import { NewModel } from "@/components/decisions/new-model";
import { PageHeader } from "@/components/shell";
import { ErrorNotice, Loading, Panel, Tabs } from "@/components/ui";
import { type DecisionModelOut, type DecisionModelSummary, type DecisionRunSummary, apiGet } from "@/lib/api/client";
import { useProject } from "@/lib/api/hooks";

type Tab = "model" | "brief";

export default function DecisionsPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const models = useQuery({ queryKey: ["decision-models", projectId], queryFn: ({ signal }) => apiGet<DecisionModelSummary[]>(`/projects/${projectId}/decision-models`, { signal }) });
  const [selected, setSelected] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [tab, setTab] = useState<Tab>("model");
  const [runs, setRuns] = useState<DecisionRunSummary[]>([]);
  const onRuns = useCallback((r: DecisionRunSummary[]) => setRuns(r), []);
  const id = selected ?? models.data?.[0]?.id ?? null;
  const model = useQuery({ queryKey: ["decision-model", id ?? "none"], enabled: Boolean(id), queryFn: ({ signal }) => apiGet<DecisionModelOut>(`/decision-models/${id}`, { signal }) });
  const showNew = creating || (models.data !== undefined && models.data.length === 0);

  return (
    <div className="space-y-4">
      <PageHeader
        title="Decision Lab"
        subtitle="Find the best feasible plan under explicit limits, test it against uncertainty, and record the decision. Results depend on the model you state; nothing is executed automatically."
        crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
      />
      {models.error && <ErrorNotice error={models.error} />}
      <div className="grid gap-4 xl:grid-cols-[300px_minmax(0,1fr)]">
        <Panel title="Models" bodyClassName="p-0">
          {models.isLoading ? (
            <Loading />
          ) : (
            <ul aria-label="Decision models" className="divide-y divide-line">
              {(models.data ?? []).map((m) => (
                <li key={m.id}>
                  <button type="button" aria-current={id === m.id && !showNew} onClick={() => (setSelected(m.id), setCreating(false))} className={`w-full px-4 py-2 text-left text-[13px] hover:bg-surface-2 ${id === m.id && !showNew ? "bg-accent-soft/40" : ""}`}>
                    {m.name}{" "}
                    <span className="text-[11px] text-ink-3">
                      rev {m.current_revision} · {m.variables} {m.variables === 1 ? "variable" : "variables"} · {m.constraints} {m.constraints === 1 ? "constraint" : "constraints"}
                    </span>
                  </button>
                </li>
              ))}
              <li>
                <button type="button" onClick={() => setCreating(true)} className="w-full px-4 py-2 text-left text-[13px] text-accent hover:bg-surface-2">
                  + New model
                </button>
              </li>
            </ul>
          )}
        </Panel>
        <div className="space-y-4">
          {showNew ? (
            <NewModel projectId={projectId} onCreated={(newId) => (setSelected(newId), setCreating(false), setTab("model"))} />
          ) : model.error ? (
            <ErrorNotice error={model.error} />
          ) : !model.data ? (
            <Loading />
          ) : (
            <>
              <Tabs<Tab>
                label="Decision views"
                active={tab}
                onChange={setTab}
                tabs={[
                  { id: "model", label: "Model and runs" },
                  { id: "brief", label: "Decision brief" },
                ]}
              />
              {tab === "model" ? <ModelPanel key={`${model.data.id}-${model.data.current_revision}`} model={model.data} onRuns={onRuns} /> : <BriefPanel modelId={model.data.id} runs={runs} />}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
