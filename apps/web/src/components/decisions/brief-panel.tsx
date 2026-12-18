"use client";

// Decision briefs: frozen at creation, recommendation must be a checked feasible solve, and
// a named person approves or rejects once. Nothing is executed by approving.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button, ErrorNotice, Panel, Tag } from "@/components/ui";
import { type DecisionBrief, type DecisionRunSummary, apiGet, apiPost } from "@/lib/api/client";
import { formatDateTime, formatNumber } from "@/lib/format";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const TONE: Record<string, "accent" | "warn" | "neutral"> = { approved: "accent", rejected: "warn", draft: "neutral", superseded: "neutral" };

export function BriefPanel({ modelId, runs }: { modelId: string; runs: DecisionRunSummary[] }) {
  const qc = useQueryClient();
  const briefs = useQuery({ queryKey: ["decision-briefs", modelId], queryFn: ({ signal }) => apiGet<DecisionBrief[]>(`/decision-models/${modelId}/briefs`, { signal }) });
  const solves = runs.filter((r) => r.kind === "solve");
  const feasible = solves.filter((r) => r.summary.recommendation_allowed === true);
  const mcs = runs.filter((r) => r.kind === "monte_carlo");
  const [title, setTitle] = useState("");
  const [problem, setProblem] = useState("");
  const [rec, setRec] = useState("");
  const [alts, setAlts] = useState<string[]>([]);
  const [mc, setMc] = useState("");
  const [risks, setRisks] = useState("");
  const [supersedes, setSupersedes] = useState("");
  const [who, setWho] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<unknown>(null);
  const act = async (fn: () => Promise<unknown>) => {
    setError(null);
    try {
      await fn();
      await qc.invalidateQueries({ queryKey: ["decision-briefs", modelId] });
    } catch (e) {
      setError(e);
    }
  };
  const create = () =>
    act(async () => {
      await apiPost(`/decision-models/${modelId}/briefs`, {
        title,
        problem,
        recommended_run_id: rec,
        alternative_run_ids: alts,
        ...(mc ? { uncertainty_run_id: mc } : {}),
        ...(supersedes ? { supersedes_id: supersedes } : {}),
        risks: risks.split("\n").map((r) => r.trim()).filter(Boolean),
      });
      setTitle("");
      setProblem("");
    });
  const decide = (id: string, decision: "approved" | "rejected") => act(() => apiPost(`/decision-briefs/${id}/decision`, { decision, decided_by: who, note }));
  const label = (r: DecisionRunSummary) => `${r.label} · rev ${r.revision} · ${r.status}${typeof r.summary.objective === "number" ? ` · ${formatNumber(r.summary.objective, 6)}` : ""}`;

  return (
    <div className="space-y-4">
      <Panel title="New decision brief">
        <div className="space-y-2 text-[13px]">
          <input aria-label="Brief title" placeholder="Title" className={cls} value={title} maxLength={200} onChange={(e) => setTitle(e.target.value)} />
          <textarea aria-label="Problem statement" placeholder="The decision to be made, and why" rows={3} className="w-full rounded border border-line-strong bg-surface p-2" value={problem} onChange={(e) => setProblem(e.target.value)} />
          <label className="block">
            Recommended option (a feasible solve)
            <select aria-label="Recommended run" className={cls} value={rec} onChange={(e) => setRec(e.target.value)}>
              <option value="">Choose…</option>
              {feasible.map((r) => (
                <option key={r.id} value={r.id}>
                  {label(r)}
                </option>
              ))}
            </select>
          </label>
          {solves.length > 1 && (
            <fieldset>
              <legend className="text-[12px] text-ink-2">Alternatives to show (any status)</legend>
              {solves
                .filter((r) => r.id !== rec)
                .map((r) => (
                  <label key={r.id} className="flex items-center gap-1.5 text-[12px]">
                    <input type="checkbox" checked={alts.includes(r.id)} onChange={(e) => setAlts(e.target.checked ? [...alts, r.id] : alts.filter((x) => x !== r.id))} />
                    {label(r)}
                  </label>
                ))}
            </fieldset>
          )}
          <label className="block">
            Uncertainty analysis (optional)
            <select aria-label="Uncertainty run" className={cls} value={mc} onChange={(e) => setMc(e.target.value)}>
              <option value="">None</option>
              {mcs.map((r) => (
                <option key={r.id} value={r.id}>
                  {r.label} · {formatDateTime(r.created_at)}
                </option>
              ))}
            </select>
          </label>
          <textarea aria-label="Risks" placeholder="Risks, one per line" rows={2} className="w-full rounded border border-line-strong bg-surface p-2" value={risks} onChange={(e) => setRisks(e.target.value)} />
          {(briefs.data ?? []).some((b) => b.status === "approved") && (
            <label className="block">
              Replaces an approved brief (optional)
              <select aria-label="Supersedes" className={cls} value={supersedes} onChange={(e) => setSupersedes(e.target.value)}>
                <option value="">No</option>
                {(briefs.data ?? [])
                  .filter((b) => b.status === "approved")
                  .map((b) => (
                    <option key={b.id} value={b.id}>
                      {b.title}
                    </option>
                  ))}
              </select>
            </label>
          )}
          <Button variant="primary" disabled={!title.trim() || !problem.trim() || !rec} onClick={() => void create()}>
            Create draft brief
          </Button>
          {feasible.length === 0 && <p className="text-[12px] text-ink-3">Run a solve that finds a feasible solution first; infeasible or unchecked results cannot be recommended.</p>}
        </div>
      </Panel>
      {error != null && <ErrorNotice error={error} />}
      <Panel title="Briefs" bodyClassName="p-0">
        {(briefs.data ?? []).length === 0 ? (
          <p className="p-4 text-[13px] text-ink-3">No briefs yet.</p>
        ) : (
          <ul aria-label="Briefs" className="divide-y divide-line">
            {(briefs.data ?? []).map((b) => {
              const r = b.content.recommended as { objective: number | null; label: string };
              return (
                <li key={b.id} className="space-y-2 px-4 py-3 text-[13px]">
                  <p className="flex flex-wrap items-center gap-2">
                    <strong>{b.title}</strong>
                    <Tag tone={TONE[b.status] ?? "neutral"}>{b.status}</Tag>
                    <span className="text-ink-3">
                      recommends {r.label} ({formatNumber(r.objective, 6)}) · {formatDateTime(b.created_at)}
                    </span>
                    <a className="text-accent hover:underline" href={`/api/axiom/decision-briefs/${b.id}/export`} download>
                      Report (.html)
                    </a>
                  </p>
                  {b.decided_by && (
                    <p className="text-[12px] text-ink-2">
                      {b.status} by {b.decided_by} on {formatDateTime(b.decided_at ?? b.created_at)}
                      {b.decision_note ? ` — ${b.decision_note}` : ""}
                    </p>
                  )}
                  {b.status === "draft" && (
                    <div className="grid gap-2 sm:grid-cols-[1fr_1fr_auto_auto]">
                      <input aria-label={`Decided by for ${b.title}`} placeholder="Your name and role" className={cls} value={who} maxLength={80} onChange={(e) => setWho(e.target.value)} />
                      <input aria-label={`Decision note for ${b.title}`} placeholder="Note (optional)" className={cls} value={note} onChange={(e) => setNote(e.target.value)} />
                      <Button variant="primary" disabled={!who.trim()} onClick={() => void decide(b.id, "approved")}>
                        Approve
                      </Button>
                      <Button disabled={!who.trim()} onClick={() => void decide(b.id, "rejected")}>
                        Reject
                      </Button>
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
        <p className="border-t border-line p-3 text-[11px] text-ink-3">Approving records a human decision. Axiom does not act on it.</p>
      </Panel>
    </div>
  );
}
