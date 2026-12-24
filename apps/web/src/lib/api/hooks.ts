"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  type AdvisorGoal,
  type AnalysisResultOut,
  type AnalysisResultSummary,
  type MethodInfo,
  type ModelPredictionOut,
  type ModelTypeInfo,
  type ModelVersionOut,
  type ModelVersionSummary,
  type Dataset,
  type DatasetVersion,
  type Job,
  type Page,
  type Preview,
  type ProfileReport,
  type Me,
  type Project,
  type LineageOut,
  type NodeRunOut,
  type NodeTypeInfo,
  type QualityReport,
  type RevisionOut,
  type WorkflowOut,
  type ScatterResult,
  type Rejects,
  ApiError,
  TERMINAL_JOB_STATES,
  apiGet,
  apiPost,
} from "./client";

export const keys = {
  projects: ["projects"] as const,
  project: (id: string) => ["project", id] as const,
  datasets: (pid: string) => ["datasets", pid] as const,
  dataset: (id: string) => ["dataset", id] as const,
  versions: (id: string) => ["versions", id] as const,
  profile: (vid: string) => ["profile", vid] as const,
  preview: (vid: string, offset: number, limit: number) => ["preview", vid, offset, limit] as const,
  rejects: (vid: string) => ["rejects", vid] as const,
  quality: (vid: string) => ["quality", vid] as const,
  scatter: (vid: string, x: string, y: string) => ["scatter", vid, x, y] as const,
  job: (id: string) => ["job", id] as const,
  jobs: (pid: string) => ["jobs", pid] as const,
};

export function useProjects() {
  return useQuery({
    queryKey: keys.projects,
    queryFn: ({ signal }) => apiGet<Page<Project>>("/projects?limit=200", { signal }),
  });
}

export function useProject(id: string) {
  return useQuery({
    queryKey: keys.project(id),
    queryFn: ({ signal }) => apiGet<Project>(`/projects/${id}`, { signal }),
  });
}

export function useCreateProject() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; description?: string | null }) => apiPost<Project>("/projects", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.projects }),
  });
}

export function useDatasets(projectId: string) {
  return useQuery({
    queryKey: keys.datasets(projectId),
    queryFn: ({ signal }) => apiGet<Page<Dataset>>(`/projects/${projectId}/datasets?limit=200`, { signal }),
  });
}

export function useDataset(id: string) {
  return useQuery({
    queryKey: keys.dataset(id),
    queryFn: ({ signal }) => apiGet<Dataset>(`/datasets/${id}`, { signal }),
  });
}

export function useVersions(id: string) {
  return useQuery({
    queryKey: keys.versions(id),
    queryFn: ({ signal }) => apiGet<DatasetVersion[]>(`/datasets/${id}/versions`, { signal }),
  });
}

export function useProfile(versionId: string | undefined) {
  return useQuery({
    queryKey: keys.profile(versionId ?? "none"),
    enabled: Boolean(versionId),
    queryFn: ({ signal }) => apiGet<ProfileReport>(`/dataset-versions/${versionId}/profile`, { signal }),
    retry: (count, err) => !(err instanceof ApiError && err.status === 404) && count < 2,
    // The profile job is chained after import and may still be running when the dataset
    // page opens: keep checking (bounded) while the profile does not exist yet.
    refetchInterval: (q) => profileRefetchInterval(q.state.error, q.state.errorUpdateCount),
  });
}

export const PROFILE_POLLS = 30;

/** Poll every 2 s while the profile is "not found" (job still running), at most PROFILE_POLLS times. */
export function profileRefetchInterval(error: unknown, errorCount: number): number | false {
  return error instanceof ApiError && error.status === 404 && errorCount < PROFILE_POLLS ? 2000 : false;
}

export function usePreview(versionId: string, offset: number, limit: number, basePath?: string) {
  const base = basePath ?? `/dataset-versions/${versionId}/preview`;
  return useQuery({
    queryKey: [...keys.preview(versionId, offset, limit), base],
    queryFn: ({ signal }) => apiGet<Preview>(`${base}?offset=${offset}&limit=${limit}`, { signal }),
    placeholderData: (prev) => prev,
  });
}

export function useQuality(versionId: string) {
  return useQuery({
    queryKey: keys.quality(versionId),
    queryFn: ({ signal }) => apiGet<QualityReport>(`/dataset-versions/${versionId}/quality`, { signal }),
    retry: (count, err) => !(err instanceof ApiError && err.status === 404) && count < 2,
  });
}

export function useScatter(versionId: string, x: string | null, y: string | null) {
  return useQuery({
    queryKey: keys.scatter(versionId, x ?? "", y ?? ""),
    enabled: Boolean(x && y && x !== y),
    queryFn: ({ signal }) =>
      apiGet<ScatterResult>(
        `/dataset-versions/${versionId}/scatter?x=${encodeURIComponent(x ?? "")}&y=${encodeURIComponent(y ?? "")}`,
        { signal },
      ),
  });
}

export function useNodeTypes() {
  return useQuery({
    queryKey: ["node-types"],
    queryFn: ({ signal }) => apiGet<NodeTypeInfo[]>("/node-types", { signal }),
    staleTime: Infinity,
  });
}

export function useWorkflows(projectId: string) {
  return useQuery({
    queryKey: ["workflows", projectId],
    queryFn: ({ signal }) => apiGet<Page<WorkflowOut>>(`/projects/${projectId}/workflows?limit=200`, { signal }),
  });
}

export function useWorkflow(workflowId: string) {
  return useQuery({
    queryKey: ["workflow", workflowId],
    queryFn: ({ signal }) => apiGet<WorkflowOut>(`/workflows/${workflowId}`, { signal }),
    staleTime: Infinity,
  });
}

export function useRevisions(workflowId: string) {
  return useQuery({
    queryKey: ["revisions", workflowId],
    queryFn: ({ signal }) => apiGet<RevisionOut[]>(`/workflows/${workflowId}/revisions`, { signal }),
  });
}

/** Node runs of a workflow run; polls while the run is active. */
export function useRunNodes(runId: string | null, active: boolean) {
  return useQuery({
    queryKey: ["run-nodes", runId ?? "none"],
    enabled: Boolean(runId),
    queryFn: ({ signal }) => apiGet<NodeRunOut[]>(`/runs/${runId}/nodes`, { signal }),
    refetchInterval: active ? 1000 : false,
  });
}

export function useLineage(versionId: string, enabled: boolean) {
  return useQuery({
    queryKey: ["lineage", versionId],
    enabled,
    queryFn: ({ signal }) => apiGet<LineageOut>(`/dataset-versions/${versionId}/lineage`, { signal }),
  });
}

export function useRejects(versionId: string, enabled: boolean) {
  return useQuery({
    queryKey: keys.rejects(versionId),
    enabled,
    queryFn: ({ signal }) => apiGet<Rejects>(`/dataset-versions/${versionId}/rejects`, { signal }),
  });
}

/** Poll a job until it reaches a terminal state (honours a 1 s cadence). */
export function useJob(jobId: string | null) {
  return useQuery({
    queryKey: keys.job(jobId ?? "none"),
    enabled: Boolean(jobId),
    queryFn: ({ signal }) => apiGet<Job>(`/jobs/${jobId}`, { signal }),
    refetchInterval: (q) => (q.state.data && TERMINAL_JOB_STATES.has(q.state.data.state) ? false : 1000),
  });
}

export function useProjectJobs(projectId: string) {
  return useQuery({
    queryKey: keys.jobs(projectId),
    queryFn: ({ signal }) => apiGet<Page<Job>>(`/projects/${projectId}/jobs?limit=20`, { signal }),
    refetchInterval: (q) =>
      q.state.data?.items.some((j) => !TERMINAL_JOB_STATES.has(j.state)) ? 1500 : 10000,
  });
}

export function useJobAction(projectId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ jobId, action }: { jobId: string; action: "cancel" | "retry" }) =>
      apiPost<Job>(`/jobs/${jobId}/${action}`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.jobs(projectId) }),
  });
}

export function useStatMethods() {
  return useQuery({
    queryKey: ["stat-methods"],
    queryFn: ({ signal }) => apiGet<MethodInfo[]>("/stat-methods", { signal }),
    staleTime: Infinity,
  });
}

export function useAdvisorGoals() {
  return useQuery({
    queryKey: ["advisor-goals"],
    queryFn: ({ signal }) => apiGet<AdvisorGoal[]>("/stat-advisor/goals", { signal }),
    staleTime: Infinity,
  });
}

export function useAnalysisResults(projectId: string) {
  return useQuery({
    queryKey: ["analysis-results", projectId],
    queryFn: ({ signal }) =>
      apiGet<Page<AnalysisResultSummary>>(`/projects/${projectId}/analysis-results?limit=50`, { signal }),
  });
}

export function useAnalysisResult(resultId: string | null) {
  return useQuery({
    queryKey: ["analysis-result", resultId ?? "none"],
    enabled: Boolean(resultId),
    queryFn: ({ signal }) => apiGet<AnalysisResultOut>(`/analysis-results/${resultId}`, { signal }),
    staleTime: Infinity, // results are immutable
  });
}


export function useModelTypes() {
  return useQuery({
    queryKey: ["model-types"],
    queryFn: ({ signal }) => apiGet<ModelTypeInfo[]>("/ml/model-types", { signal }),
    staleTime: Infinity,
  });
}

export function useModels(projectId: string) {
  return useQuery({
    queryKey: ["models", projectId],
    queryFn: ({ signal }) => apiGet<Page<ModelVersionSummary>>(`/projects/${projectId}/models?limit=50`, { signal }),
  });
}

export function useModel(modelId: string | null) {
  return useQuery({
    queryKey: ["model", modelId ?? "none"],
    enabled: Boolean(modelId),
    queryFn: ({ signal }) => apiGet<ModelVersionOut>(`/models/${modelId}`, { signal }),
    staleTime: Infinity, // model versions are immutable
  });
}

export function useModelPredictions(modelId: string | null) {
  return useQuery({
    queryKey: ["model-predictions", modelId ?? "none"],
    enabled: Boolean(modelId),
    queryFn: ({ signal }) => apiGet<Page<ModelPredictionOut>>(`/models/${modelId}/predictions?limit=20`, { signal }),
  });
}

/** Who is signed in (server mode), or the implicit local user. */
export function useMe() {
  return useQuery({
    queryKey: ["me"],
    queryFn: ({ signal }) => apiGet<Me>("/me", { signal }),
    staleTime: 60_000,
  });
}
