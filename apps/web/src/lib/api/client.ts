// Typed client for the BFF (/api/axiom/*). Types are generated from the API's OpenAPI schema.
import type { components } from "./schema";

export type Schemas = components["schemas"];
export type CopilotStatus = Schemas["CopilotStatus"];
export type CopilotConversation = Schemas["ConversationOut"];
export type CopilotConversationSummary = Schemas["ConversationSummary"];
export type CopilotAction = Schemas["CopilotActionOut"];
export type CopilotSegment = Schemas["CopilotSegment"];
export type CopilotSent = Schemas["CopilotTransmissions"];
export type ReportOut = Schemas["ReportOut"];
export type ReportDefinition = Schemas["ReportDefinition"];
export type RenderOut = Schemas["RenderOut"];
export type ReportSource = Schemas["SourceItem"];
export type VerifyOut = Schemas["VerifyOut"];
export type ScheduleOut = Schemas["ScheduleOut"];
export type SchedulePreview = Schemas["PreviewItem"];
export type Project = Schemas["ProjectOut"];
export type Job = Schemas["JobOut"];
export type Run = Schemas["RunOut"];
export type Upload = Schemas["UploadOut"];
export type SourceInspection = Schemas["SourceInspection"];
export type SourceFormat = Schemas["SourceFormat"];
export type XlsxOptions = Schemas["XlsxOptions"];
export type ImportOptions = Schemas["ImportOptions"];
export type CsvDialect = Schemas["CsvDialect"];
export type ColumnSpec = Schemas["ColumnSpec"];
export type ImportRequest = Schemas["ImportRequest"];
export type Dataset = Schemas["DatasetOut"];
export type DatasetVersion = Schemas["DatasetVersionOut"];
export type Preview = Schemas["PreviewOut"];
export type ProfileReport = Schemas["ProfileReportOut"];
export type DatasetProfile = Schemas["DatasetProfile"];
export type ColumnProfile = Schemas["ColumnProfile"];
export type Rejects = Schemas["RejectsOut"];
export type QualityRule = Schemas["QualityRule"];
export type QualityReport = Schemas["QualityReportOut"];
export type RuleResult = Schemas["RuleResult"];
export type ScatterResult = Schemas["ScatterResult"];
export type NodeTypeInfo = Schemas["NodeTypeInfo"];
export type PortInfo = Schemas["PortInfo"];
export type WorkflowOut = Schemas["WorkflowOut"];
export type RevisionOut = Schemas["RevisionOut"];
export type WorkflowDocument = Schemas["WorkflowDocument"];
export type WorkflowGraph = Schemas["WorkflowGraph"];
export type NodeSpec = Schemas["NodeSpec"];
export type EdgeSpec = Schemas["EdgeSpec"];
export type ValidationReport = Schemas["ValidationReport"];
export type ValidationIssue = Schemas["ValidationIssue"];
export type NodeRunOut = Schemas["NodeRunOut"];
export type LineageOut = Schemas["LineageOut"];
export type SqlExportOut = Schemas["SqlExportOut"];
export type QueryRunOut = Schemas["QueryRunOut"];
export type DatasetSchemaT = Schemas["DatasetSchema"];
export type LogicalType = Schemas["LogicalType"];
export type Notice = Schemas["Notice"];
export type ModelVersionSummary = Schemas["ModelVersionSummaryOut"];
export type QualDocument = Schemas["DocumentOut"];
export type QualDocumentDetail = Schemas["DocumentDetail"];
export type QualCodebook = Schemas["CodebookOut"];
export type QualCode = Schemas["Code"];
export type QualAnnotation = Schemas["AnnotationOut"];
export type QualAnalysis = Schemas["AnalysisOut"];
export type QualMemo = Schemas["MemoOut"];
export type QualMixed = Schemas["MixedOut"];
export type QualImportReport = Schemas["ImportReport"];
export type DecisionModelOut = Schemas["DecisionModelOut"];
export type DecisionModelSummary = Schemas["DecisionModelSummary"];
export type DecisionRunOut = Schemas["DecisionRunOut"];
export type DecisionRunSummary = Schemas["DecisionRunSummary"];
export type DecisionBrief = Schemas["BriefOut"];
export type OptimizationModel = Schemas["OptimizationModel"];
export type SolveResult = Schemas["SolveResult"];
export type MonteCarloResult = Schemas["MonteCarloResult"];
export type TemplateInfo = Schemas["TemplateInfo"];
export type SimulationResult = Schemas["SimulationResult"];
export type ModelVersionOut = Schemas["ModelVersionOut"];
export type ModelEnvelope = Schemas["ModelEnvelope"];
export type ModelResult = Schemas["ModelResult"];
export type CandidateResult = Schemas["CandidateResult"];
export type MetricValue = Schemas["MetricValue"];
export type ModelPredictionOut = Schemas["ModelPredictionOut"];
/** GET /ml/model-types (catalog metadata). */
export type ModelTypeInfo = { id: string; task: string; title: string; description: string; baseline: boolean; tuning_grid: Record<string, unknown[]>; default: boolean };
export type MethodInfo = Schemas["MethodInfo"];
export type StatEnvelope = Schemas["StatEnvelope"];
export type StatisticalResult = Schemas["StatisticalResult"];
export type ResultTable = Schemas["ResultTable"];
export type AnalysisResultOut = Schemas["AnalysisResultOut"];
export type AnalysisResultSummary = Schemas["AnalysisResultSummaryOut"];
export type AdvisorGoal = Schemas["AdvisorGoal"];
export type AdvisorRequest = Schemas["AdvisorRequest"];
export type AdvisorResponse = Schemas["AdvisorResponse"];
export type Recommendation = Schemas["Recommendation"];
export type PowerRequest = Schemas["PowerRequest"];
export type PowerResult = Schemas["PowerResult"];
export type Me = Schemas["MeOut"];
export type Member = Schemas["MemberOut"];
export type AuditEvent = Schemas["AuditEventOut"];
export type Role = Member["role"];
export type SecretOut = Schemas["SecretOut"];
export type ConnectionOut = Schemas["ConnectionOut"];
export type DatasetSourceOut = Schemas["DatasetSourceOut"];
export type Page<T> = { items: T[]; total: number; limit: number; offset: number };

const BASE = "/api/axiom";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly requestId: string | null,
    readonly details: Record<string, unknown> = {},
  ) {
    super(message);
  }
}

/** Server mode: where the browser goes to sign in, coming back to ``returnTo`` afterwards. */
export function signInUrl(returnTo: string): string {
  return `${BASE}/auth/login?return_to=${encodeURIComponent(returnTo)}`;
}

function sendToSignIn(): void {
  if (typeof window === "undefined" || window.location.pathname.startsWith("/sign-in")) return;
  window.location.assign(signInUrl(window.location.pathname + window.location.search));
}

async function parse<T>(res: Response): Promise<T> {
  if (res.ok) return (await res.json()) as T;
  let body: { code?: string; message?: string; request_id?: string | null; details?: Record<string, unknown> } = {};
  try {
    body = await res.json();
  } catch {
    /* non-JSON error */
  }
  if (res.status === 401 && body.code === "not_signed_in") sendToSignIn();
  throw new ApiError(
    res.status,
    body.code ?? "http_error",
    body.message ?? `Request failed (${res.status})`,
    body.request_id ?? res.headers.get("x-request-id"),
    body.details ?? {},
  );
}

export async function apiGet<T>(path: string, init?: { signal?: AbortSignal }): Promise<T> {
  return parse<T>(await fetch(`${BASE}${path}`, { signal: init?.signal, cache: "no-store" }));
}

export async function apiPost<T>(path: string, body: unknown): Promise<T> {
  return parse<T>(
    await fetch(`${BASE}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-axiom-csrf": "1" },
      body: JSON.stringify(body ?? {}),
    }),
  );
}

export async function uploadFile(projectId: string, file: File): Promise<Upload> {
  return parse<Upload>(
    await fetch(`${BASE}/projects/${projectId}/uploads`, {
      method: "POST",
      headers: {
        "content-type": "application/octet-stream",
        "x-axiom-csrf": "1",
        "x-axiom-filename": encodeURIComponent(file.name),
      },
      body: file,
    }),
  );
}

export function downloadUrl(artifactId: string): string {
  return `${BASE}/artifacts/${artifactId}/download`;
}

export const TERMINAL_JOB_STATES = new Set(["succeeded", "failed", "cancelled", "interrupted"]);
