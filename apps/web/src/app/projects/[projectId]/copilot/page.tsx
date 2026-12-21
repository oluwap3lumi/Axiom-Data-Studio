"use client";

// Optional AI copilot. Off unless the server is configured with a provider. Assistant text is
// rendered as plain text only (no HTML, links or images), and the server has already replaced
// claim references with stored values and withheld any number it could not trace.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, ErrorNotice, Loading, Panel, ScrollArea, Tag } from "@/components/ui";
import {
  type CopilotAction,
  type CopilotConversation,
  type CopilotConversationSummary,
  type CopilotSegment,
  type CopilotSent,
  type CopilotStatus,
  apiGet,
  apiPost,
} from "@/lib/api/client";
import { useProject } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

const pre = "max-h-64 overflow-auto whitespace-pre-wrap break-words rounded border border-line bg-surface-2 p-2 font-mono text-[11px]";

type ClaimInfo = { label?: string; evidence?: { method?: string; sha256?: string; pointer?: string } };

function Segment({ s }: { s: CopilotSegment }) {
  if (s.type === "text") return <>{s.text}</>;
  if (s.type === "claim") {
    const c = (s.claim ?? {}) as ClaimInfo;
    const title = `${c.label ?? ""} · ${c.evidence?.method ?? ""} · ${c.evidence?.pointer ?? ""} · ${c.evidence?.sha256 ?? ""}`;
    return (
      <span title={title} className="rounded bg-accent-soft px-1 font-medium text-accent">
        {s.text}
        <span className="sr-only"> (stored result: {title})</span>
      </span>
    );
  }
  if (s.type === "user_number") {
    return (
      <span title="A number you typed, not a result" className="underline decoration-dotted">
        {s.text}
        <span className="sr-only"> (your number, not a result)</span>
      </span>
    );
  }
  return (
    <span title={`The assistant wrote “${s.text}”, which is not in anything Axiom gave it.`} className="rounded border border-warn/40 bg-warn-soft px-1 text-[12px] text-warn">
      number withheld
    </span>
  );
}

function ActionCard({ action, onDecide, busy }: { action: CopilotAction; onDecide: (id: string, verb: "approve" | "reject") => void; busy: boolean }) {
  const pending = action.status === "pending";
  const failure = action.status === "failed" ? String((action.result as { message?: string } | null)?.message ?? "") : "";
  return (
    <li className="rounded border border-line p-3 text-[13px]">
      <p className="flex flex-wrap items-center gap-2">
        <Tag tone={pending ? "warn" : action.status === "executed" ? "accent" : "neutral"}>
          {pending ? "needs your approval" : action.status === "executed" ? (action.kind === "share" ? "approved to send" : "done") : action.status}
        </Tag>
        <span className="font-medium">{action.summary}</span>
      </p>
      {failure && <p className="mt-1 text-danger">{failure}</p>}
      <details className="mt-2" open={pending}>
        <summary className="cursor-pointer text-[12px] text-ink-2">{action.kind === "share" ? (action.delivered ? "Exactly what was sent" : action.status === "rejected" ? "What was requested" : "Exactly what will be sent") : "Exact settings"}</summary>
        <ScrollArea as="pre" label="Exact content" className={`${pre} mt-1`}>{JSON.stringify(action.kind === "share" ? action.payload : action.args, null, 2)}</ScrollArea>
      </details>
      {pending && (
        <div className="mt-2 flex gap-2">
          <Button variant="primary" disabled={busy} aria-label={`Approve: ${action.summary}`} onClick={() => onDecide(action.id, "approve")}>
            Approve
          </Button>
          <Button disabled={busy} aria-label={`Reject: ${action.summary}`} onClick={() => onDecide(action.id, "reject")}>
            Reject
          </Button>
        </div>
      )}
    </li>
  );
}

function SentLog({ id }: { id: string }) {
  const sent = useQuery({ queryKey: ["copilot-sent", id], queryFn: ({ signal }) => apiGet<CopilotSent>(`/copilot/conversations/${id}/sent`, { signal }), gcTime: 0 });
  if (sent.error) return <ErrorNotice error={sent.error} />;
  if (!sent.data) return <Loading />;
  return (
    <div className="space-y-2">
      <p className="text-[12px] text-ink-2">The raw conversation as exchanged with {sent.data.destination}, before Axiom checks numbers.</p>
      <ScrollArea as="pre" label="Raw messages" className={pre}>{JSON.stringify(sent.data.messages, null, 2)}</ScrollArea>
      <details>
        <summary className="cursor-pointer text-[12px] text-ink-2">Instructions and tools sent with every message</summary>
        <ScrollArea as="pre" label="Exact content" className={`${pre} mt-1`}>{`${sent.data.system}\n\n${JSON.stringify(sent.data.tools, null, 2)}`}</ScrollArea>
      </details>
    </div>
  );
}

function Conversation({ id, maxCost }: { id: string; maxCost: number | null | undefined }) {
  const qc = useQueryClient();
  const key = ["copilot", id];
  const conv = useQuery({ queryKey: key, queryFn: ({ signal }) => apiGet<CopilotConversation>(`/copilot/conversations/${id}`, { signal }), refetchInterval: (q) => (q.state.data?.busy ? 3000 : false) });
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [showSent, setShowSent] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const act = async (fn: () => Promise<CopilotConversation>) => {
    setBusy(true);
    setError(null);
    try {
      qc.setQueryData(key, await fn());
      await qc.invalidateQueries({ queryKey: ["copilot-list"] });
      return true;
    } catch (e) {
      setError(e);
      await qc.invalidateQueries({ queryKey: key });
      return false;
    } finally {
      setBusy(false);
    }
  };
  const send = async (message: string) => {
    if (await act(() => apiPost<CopilotConversation>(`/copilot/conversations/${id}/messages`, { text: message }))) setText("");
  };
  if (conv.error) return <ErrorNotice error={conv.error} />;
  const c = conv.data;
  if (!c) return <Loading />;
  const working = busy || c.busy;
  const undelivered = c.actions.some((a) => a.status !== "pending" && !a.delivered);
  return (
    <div className="space-y-4">
      <Panel title="Conversation" actions={<Button onClick={() => setShowSent(!showSent)}>{showSent ? "Hide what was sent" : "Show what was sent"}</Button>}>
        {showSent && <SentLog key={c.entries.length} id={id} />}
        <ol aria-label="Messages" aria-live="polite" className="mt-3 space-y-3 text-[13px]">
          {c.entries
            .filter((e) => e.segments.length > 0 || e.tools.length > 0)
            .map((e) => (
              <li key={e.seq} className={e.kind === "user" ? "rounded bg-surface-2 p-2" : ""}>
                <p className="text-[11px] font-semibold uppercase tracking-wider text-ink-3">{e.kind === "user" ? "You" : e.kind === "assistant" ? "Assistant (AI)" : "Axiom"}</p>
                {e.segments.length > 0 && (
                  <p className="whitespace-pre-wrap">
                    {e.segments.map((s, i) => (
                      <Segment key={i} s={s} />
                    ))}
                  </p>
                )}
                {e.tools.length > 0 && <p className="text-[12px] text-ink-3">Used: {e.tools.join(", ")}</p>}
              </li>
            ))}
        </ol>
        {c.entries.length === 0 && <p className="text-[13px] text-ink-3">Ask about your datasets, which method to use, or a stored result.</p>}
        {working && <Loading label="Waiting for the assistant…" />}
        {error != null && <ErrorNotice error={error} />}
        <form
          className="mt-3 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (text.trim()) void send(text);
          }}
        >
          <textarea aria-label="Message" rows={2} maxLength={8000} value={text} onChange={(e) => setText(e.target.value)} className="w-full rounded border border-line-strong bg-surface p-2 text-[13px]" />
          <Button type="submit" variant="primary" disabled={working || !text.trim()}>
            Send
          </Button>
        </form>
        {undelivered && (
          <p className="mt-2 flex flex-wrap items-center gap-2 text-[13px]">
            Your decision has not been sent to the assistant yet.
            <Button disabled={working} onClick={() => void send("")}>
              Send decision and continue
            </Button>
          </p>
        )}
        <p className="mt-2 text-[11px] text-ink-3">
          {(c.tokens_in + c.tokens_out).toLocaleString("en-US")} tokens used
          {c.cost_usd != null && ` · about $${c.cost_usd.toFixed(4)} at list prices`}
          {maxCost != null && ` · limit $${maxCost.toFixed(2)} per conversation`} · Highlighted numbers come from stored results. AI wording can still be wrong; check the result itself.
        </p>
      </Panel>
      {c.actions.length > 0 && (
        <Panel title="Requests">
          <ul aria-label="Requests" className="space-y-2">
            {[...c.actions].reverse().map((a) => (
              <ActionCard key={`${a.id}-${a.status}`} action={a} busy={working} onDecide={(aid, verb) => void act(() => apiPost<CopilotConversation>(`/copilot/actions/${aid}/${verb}`, {}))} />
            ))}
          </ul>
        </Panel>
      )}
    </div>
  );
}

function Start({ projectId, status, onStart }: { projectId: string; status: CopilotStatus; onStart: (id: string) => void }) {
  const qc = useQueryClient();
  const [agree, setAgree] = useState(false);
  const [share, setShare] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const start = async () => {
    setError(null);
    try {
      const c = await apiPost<CopilotConversation>(`/projects/${projectId}/copilot/conversations`, { consent: true, destination: status.destination, share_results: share });
      setAgree(false);
      await qc.invalidateQueries({ queryKey: ["copilot-list"] });
      onStart(c.id);
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Panel title="New conversation">
      <div className="space-y-2 text-[13px]">
        <p>
          <strong>{status.title}</strong> · {status.model}
          <br />
          {status.external ? <>Data goes to <strong>{status.destination}</strong> over the internet.</> : "Nothing leaves this computer."}
        </p>
        <p className="text-ink-2">{status.note}</p>
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-0.5" checked={agree} onChange={(e) => setAgree(e.target.checked)} />
          I agree to send this information to {status.destination}.
        </label>
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-0.5" checked={share} onChange={(e) => setShare(e.target.checked)} />
          Also send result values without asking each time (raw rows always need approval).
        </label>
        <Button variant="primary" disabled={!agree} onClick={() => void start()}>
          Start conversation
        </Button>
        {error != null && <ErrorNotice error={error} />}
      </div>
    </Panel>
  );
}

export default function CopilotPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const status = useQuery({ queryKey: ["copilot-status"], queryFn: ({ signal }) => apiGet<CopilotStatus>("/copilot/status", { signal }) });
  const list = useQuery({ queryKey: ["copilot-list", projectId], queryFn: ({ signal }) => apiGet<CopilotConversationSummary[]>(`/projects/${projectId}/copilot/conversations`, { signal }) });
  const [selected, setSelected] = useState<string | null>(null);
  const shown = selected ?? list.data?.[0]?.id;
  return (
    <div className="space-y-4">
      <PageHeader title="Copilot" subtitle="Optional AI help with methods, workflows and stored results. Axiom does the calculations; you approve every change and every value or row that is sent." crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]} />
      {status.error && <ErrorNotice error={status.error} />}
      {status.isLoading && <Loading />}
      {status.data && !status.data.enabled && (
        <Panel title="The copilot is off">
          <p className="text-[13px]">{status.data.note}</p>
        </Panel>
      )}
      <div className="grid gap-4 xl:grid-cols-[320px_minmax(0,1fr)]">
        <div className="space-y-4">
          {status.data?.enabled && <Start projectId={projectId} status={status.data} onStart={setSelected} />}
          {(list.data ?? []).length > 0 && (
            <Panel title="Conversations" bodyClassName="p-0">
              <ul aria-label="Conversations" className="divide-y divide-line">
                {(list.data ?? []).map((c) => (
                  <li key={c.id}>
                    <button type="button" aria-current={shown === c.id} onClick={() => setSelected(c.id)} className={`w-full px-4 py-2 text-left text-[13px] hover:bg-surface-2 ${shown === c.id ? "bg-accent-soft/40" : ""}`}>
                      <span className="block truncate">{c.title}</span>
                      <span className="text-[11px] text-ink-3">{formatDateTime(c.created_at)}</span>
                    </button>
                  </li>
                ))}
              </ul>
            </Panel>
          )}
        </div>
        {shown && <Conversation key={shown} id={shown} maxCost={status.data?.max_cost_usd} />}
      </div>
    </div>
  );
}
