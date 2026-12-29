"use client";

// Reports: assemble stored results (analyses, models, decisions, workflow outputs) and your own
// text into a report. Every number in a render is quoted from a checksummed artifact and can be
// re-verified at any time.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { type RenderOut, type ReportOut, type ReportSource, type VerifyOut, apiGet, apiPost } from "@/lib/api/client";
import { useProject } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

type Sec = { kind: string; ref_id?: string; heading: string; body?: string; tables?: string[]; chart?: { table: string; label_column: string; value_column: string } | null; rows?: number };
const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const KIND_LABEL: Record<string, string> = { text: "Your text", analysis_result: "Statistical result", model_version: "Model", decision_run: "Decision run", workflow_output: "Workflow output" };

/** Signature status of a render's three files (P8.5): signed by this deployment's key and unchanged. */
function signatureText(v: VerifyOut): { ok: boolean; text: string } {
  const sigs = v.signatures ?? [];
  if (sigs.length === 0 || sigs.every((s) => !s.signed)) return { ok: false, text: "files not signed" };
  const good = sigs.filter((s) => s.verified).length;
  if (good === sigs.length) return { ok: true, text: `${good} of ${sigs.length} files signed and unchanged (key ${sigs[0]?.key_id ?? "?"})` };
  const reasons = [...new Set(sigs.filter((s) => !s.verified).map((s) => s.reason ?? "not verified"))];
  return { ok: false, text: `${good} of ${sigs.length} files verified: ${reasons.join("; ")}` };
}

function Renders({ report }: { report: ReportOut }) {
  const qc = useQueryClient();
  const [checks, setChecks] = useState<Record<string, VerifyOut>>({});
  const [error, setError] = useState<unknown>(null);
  const render = async () => {
    setError(null);
    try {
      await apiPost<RenderOut>(`/reports/${report.id}/renders`, {});
      await qc.invalidateQueries({ queryKey: ["reports"] });
    } catch (e) {
      setError(e);
    }
  };
  const check = async (id: string) => {
    setError(null);
    try {
      const v = await apiGet<VerifyOut>(`/report-renders/${id}/verify`);
      setChecks({ ...checks, [id]: v });
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Panel title={`Renders of “${report.title}”`} actions={<Button variant="primary" onClick={() => void render()}>Render now</Button>}>
      {error != null && <ErrorNotice error={error} />}
      {report.renders.length === 0 ? (
        <p className="text-[13px] text-ink-3">Not rendered yet.</p>
      ) : (
        <ul aria-label="Renders" className="divide-y divide-line text-[13px]">
          {report.renders.map((r) => {
            const v = checks[r.id];
            return (
              <li key={r.id} className="flex flex-wrap items-center gap-2 py-2">
                <span>{formatDateTime(r.created_at)}</span>
                <span className="text-ink-3">
                  {r.claims} quoted values · {r.evidence} evidence {r.evidence === 1 ? "artifact" : "artifacts"}
                  {r.run_id ? " · scheduled" : ""}
                </span>
                {(["html", "json", "csv"] as const).map((f) => (
                  <a key={f} className="text-accent hover:underline" href={`/api/axiom/report-renders/${r.id}/export?format=${f}`} download>
                    {f.toUpperCase()}
                  </a>
                ))}
                <Button variant="ghost" onClick={() => void check(r.id)}>
                  Verify
                </Button>
                {v && (
                  <span role="status">
                    {v.verified ? <Tag tone="accent">verified</Tag> : <Tag tone="warn">mismatch</Tag>} {v.claims_checked} values checked against {v.evidence_checked} {v.evidence_checked === 1 ? "artifact" : "artifacts"}
                    {v.failures.length > 0 && `: ${v.failures.slice(0, 3).join("; ")}`}
                    {" · "}
                    {signatureText(v).ok ? <Tag tone="accent">signed</Tag> : <Tag tone="warn">signature</Tag>} {signatureText(v).text}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <p className="mt-2 text-[11px] text-ink-3">Verify re-opens every cited artifact, checks its sha256, and compares each value in the render with the stored result. It also checks the deployment's signature on the render's HTML, JSON and CSV files; a signature shows the files are unchanged, not that the content is correct.</p>
    </Panel>
  );
}

function Builder({ projectId, sources, onCreated }: { projectId: string; sources: ReportSource[]; onCreated: (id: string) => void }) {
  const qc = useQueryClient();
  const [title, setTitle] = useState("");
  const [summary, setSummary] = useState("");
  const [sections, setSections] = useState<Sec[]>([]);
  const [pick, setPick] = useState("");
  const [text, setText] = useState("");
  const [error, setError] = useState<unknown>(null);
  const src = (id?: string) => sources.find((s) => s.id === id);
  const add = () => {
    const s = src(pick);
    if (!s) return;
    setSections([...sections, { kind: s.kind, ref_id: s.id, heading: s.label, tables: s.kind === "analysis_result" ? (s.tables ?? []).slice(0, 1) : undefined, chart: null }]);
    setPick("");
  };
  const patch = (i: number, p: Partial<Sec>) => setSections(sections.map((s, j) => (j === i ? { ...s, ...p } : s)));
  const create = async () => {
    setError(null);
    try {
      const definition = {
        title,
        summary,
        sections: sections.map((s) => (s.kind === "text" ? { kind: "text", heading: s.heading, body: s.body } : { ...s, ...(s.kind === "analysis_result" ? {} : { tables: undefined }), ...(s.kind === "workflow_output" ? { rows: 20 } : {}), ...(s.chart ? {} : { chart: undefined }) })),
      };
      const r = await apiPost<ReportOut>(`/projects/${projectId}/reports`, { definition });
      await qc.invalidateQueries({ queryKey: ["reports"] });
      onCreated(r.id);
      setSections([]);
      setTitle("");
      setSummary("");
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Panel title="New report">
      <div className="space-y-3 text-[13px]">
        <input aria-label="Report title" placeholder="Title" className={cls} value={title} maxLength={200} onChange={(e) => setTitle(e.target.value)} />
        <textarea aria-label="Report summary" placeholder="Summary in your own words (shown as author text)" rows={2} className="w-full rounded border border-line-strong bg-surface p-2" value={summary} onChange={(e) => setSummary(e.target.value)} />
        <div className="grid gap-2 sm:grid-cols-[1fr_auto]">
          <select aria-label="Result to add" className={cls} value={pick} onChange={(e) => setPick(e.target.value)}>
            <option value="">Add a stored result…</option>
            {sources.map((s) => (
              <option key={s.id} value={s.id}>
                {KIND_LABEL[s.kind]}: {s.label} — {s.detail}
              </option>
            ))}
          </select>
          <Button disabled={!pick} onClick={add}>
            Add result
          </Button>
          <input aria-label="Text to add" placeholder="Or add a paragraph of your own text" className={cls} value={text} onChange={(e) => setText(e.target.value)} />
          <Button disabled={!text.trim()} onClick={() => (setSections([...sections, { kind: "text", heading: "", body: text }]), setText(""))}>
            Add text
          </Button>
        </div>
        {sections.length > 0 && (
          <ol aria-label="Report sections" className="space-y-2">
            {sections.map((s, i) => {
              const info = src(s.ref_id);
              const tableCols = info?.columns ?? [];
              return (
                <li key={i} className="rounded border border-line p-2">
                  <div className="flex items-center justify-between gap-2">
                    <span>
                      <Tag>{KIND_LABEL[s.kind]}</Tag> {s.kind === "text" ? s.body : s.heading}
                    </span>
                    <span className="flex gap-1">
                      <Button variant="ghost" disabled={i === 0} aria-label={`Move section ${i + 1} up`} onClick={() => setSections(sections.map((x, j) => (j === i - 1 ? sections[i] : j === i ? sections[i - 1] : x) as Sec))}>
                        ↑
                      </Button>
                      <Button variant="ghost" aria-label={`Remove section ${i + 1}`} onClick={() => setSections(sections.filter((_, j) => j !== i))}>
                        ✕
                      </Button>
                    </span>
                  </div>
                  {s.kind === "analysis_result" && (info?.tables ?? []).length > 0 && (
                    <div className="mt-1 flex flex-wrap gap-x-3 text-[12px]">
                      Tables:
                      {(info?.tables ?? []).map((t) => (
                        <label key={t} className="flex items-center gap-1">
                          <input type="checkbox" checked={(s.tables ?? []).includes(t)} onChange={(e) => patch(i, { tables: e.target.checked ? [...(s.tables ?? []), t] : (s.tables ?? []).filter((x) => x !== t), chart: null })} />
                          {t}
                        </label>
                      ))}
                    </div>
                  )}
                  {(s.kind === "workflow_output" || (s.kind === "analysis_result" && (s.tables ?? []).length > 0)) && tableCols.length > 1 && (
                    <div className="mt-1 grid grid-cols-[auto_1fr_1fr] items-center gap-2 text-[12px]">
                      <label className="flex items-center gap-1">
                        <input type="checkbox" checked={Boolean(s.chart)} onChange={(e) => patch(i, { chart: e.target.checked ? { table: s.kind === "workflow_output" ? "x" : (s.tables ?? [])[0] ?? "", label_column: tableCols[0] ?? "", value_column: tableCols[1] ?? "" } : null })} />
                        Bar chart
                      </label>
                      {s.chart && (
                        <>
                          <select aria-label={`Chart labels for section ${i + 1}`} className={cls} value={s.chart.label_column} onChange={(e) => patch(i, { chart: { ...(s.chart as NonNullable<Sec["chart"]>), label_column: e.target.value } })}>
                            {tableCols.map((c) => (
                              <option key={c}>{c}</option>
                            ))}
                          </select>
                          <select aria-label={`Chart values for section ${i + 1}`} className={cls} value={s.chart.value_column} onChange={(e) => patch(i, { chart: { ...(s.chart as NonNullable<Sec["chart"]>), value_column: e.target.value } })}>
                            {tableCols.map((c) => (
                              <option key={c}>{c}</option>
                            ))}
                          </select>
                        </>
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ol>
        )}
        <Button variant="primary" disabled={!title.trim() || sections.length === 0} onClick={() => void create()}>
          Create report
        </Button>
        {sources.length === 0 && <p className="text-[12px] text-ink-3">Run an analysis, model, decision or workflow first; reports quote stored results only.</p>}
        {error != null && <ErrorNotice error={error} />}
      </div>
    </Panel>
  );
}

export default function ReportsPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const reports = useQuery({ queryKey: ["reports", projectId], queryFn: ({ signal }) => apiGet<ReportOut[]>(`/projects/${projectId}/reports`, { signal }) });
  const sources = useQuery({ queryKey: ["report-sources", projectId], queryFn: ({ signal }) => apiGet<ReportSource[]>(`/projects/${projectId}/report-sources`, { signal }) });
  const [selected, setSelected] = useState<string | null>(null);
  const shown = reports.data?.find((r) => r.id === selected) ?? reports.data?.[0];
  return (
    <div className="space-y-4">
      <PageHeader title="Reports" subtitle="Assemble stored results and your own text. Every number is quoted from a checksummed result and can be re-verified; nothing is recomputed." crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]} />
      {reports.error && <ErrorNotice error={reports.error} />}
      <div className="grid gap-4 xl:grid-cols-[300px_minmax(0,1fr)]">
        <Panel title="Reports" bodyClassName="p-0">
          {reports.isLoading ? (
            <Loading />
          ) : (reports.data ?? []).length === 0 ? (
            <p className="p-4 text-[13px] text-ink-3">No reports yet.</p>
          ) : (
            <ul aria-label="Reports" className="divide-y divide-line">
              {(reports.data ?? []).map((r) => (
                <li key={r.id}>
                  <button type="button" aria-current={shown?.id === r.id} onClick={() => setSelected(r.id)} className={`w-full px-4 py-2 text-left text-[13px] hover:bg-surface-2 ${shown?.id === r.id ? "bg-accent-soft/40" : ""}`}>
                    {r.title} <span className="text-[11px] text-ink-3">{r.definition.sections.length} sections · {r.renders.length} {r.renders.length === 1 ? "render" : "renders"}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Panel>
        <div className="space-y-4">
          {shown ? <Renders report={shown} /> : <EmptyState title="No report selected">Create one below.</EmptyState>}
          <Builder projectId={projectId} sources={sources.data ?? []} onCreated={setSelected} />
        </div>
      </div>
    </div>
  );
}
