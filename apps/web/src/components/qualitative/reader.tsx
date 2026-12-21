"use client";

// Read an immutable document, select an exact passage and attach a code. Selections are
// converted to code-point offsets; the server re-checks that the quote matches the stored
// text. Machine suggestions are opt-in, drawn dashed, and count only after approval.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { Button, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { type QualAnnotation, type QualCodebook, type QualDocumentDetail, type QualMemo, apiGet, apiPost } from "@/lib/api/client";
import { segments, toCodePoints } from "@/lib/codepoints";

import { codePath } from "./codes";

type Pick = { start: number; end: number; quote: string };

function pickFrom(text: string, u16start: number, u16end: number): Pick {
  return { start: toCodePoints(text, u16start), end: toCodePoints(text, u16end), quote: text.slice(u16start, u16end) };
}

const inputCls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const STATUS_TONE: Record<string, "neutral" | "accent" | "warn"> = { approved: "accent", suggested: "warn" };

export function Reader({ projectId, documentId, codebook }: { projectId: string; documentId: string; codebook: QualCodebook | undefined }) {
  const qc = useQueryClient();
  const body = useRef<HTMLDivElement>(null);
  const doc = useQuery({ queryKey: ["qual-doc", documentId], queryFn: ({ signal }) => apiGet<QualDocumentDetail>(`/documents/${documentId}`, { signal }) });
  const annotations = useQuery({ queryKey: ["qual-ann", documentId], queryFn: ({ signal }) => apiGet<QualAnnotation[]>(`/documents/${documentId}/annotations`, { signal }) });
  const memos = useQuery({ queryKey: ["qual-memos", documentId], queryFn: ({ signal }) => apiGet<QualMemo[]>(`/projects/${projectId}/memos?document_id=${documentId}`, { signal }) });
  const [pick, setPick] = useState<Pick | null>(null);
  const [passage, setPassage] = useState("");
  const [codeId, setCodeId] = useState("");
  const [memo, setMemo] = useState("");
  const [docMemo, setDocMemo] = useState("");
  const [consent, setConsent] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState<unknown>(null);

  const loaded = doc.data?.text;
  useEffect(() => {
    const onMouseUp = () => {
      const sel = window.getSelection();
      const root = body.current;
      if (loaded === undefined || !root || !sel || sel.isCollapsed || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);
      if (!root.contains(range.startContainer) || !root.contains(range.endContainer)) return;
      const before = document.createRange();
      before.selectNodeContents(root);
      before.setEnd(range.startContainer, range.startOffset);
      const start = before.toString().length;
      setPick(pickFrom(loaded, start, start + range.toString().length));
      setMessage("");
    };
    document.addEventListener("mouseup", onMouseUp);
    return () => document.removeEventListener("mouseup", onMouseUp);
  }, [loaded]);

  if (doc.error) return <ErrorNotice error={doc.error} />;
  if (!doc.data) return <Loading />;
  const text = doc.data.text;
  const codes = (codebook?.snapshot.codes ?? []).filter((c) => !c.retired);
  const all = (annotations.data ?? []).filter((a) => a.codebook_id === codebook?.id);
  const shown = all.filter((a) => a.status === "approved" || a.status === "suggested");
  const byId = new Map(shown.map((a) => [a.id, a]));
  const nameOf = (id: string) => codePath(codebook?.snapshot.codes ?? [], id);

  const fromPassage = () => {
    const at = text.indexOf(passage);
    if (at < 0) {
      setPick(null);
      setMessage("That exact passage does not occur in this document.");
      return;
    }
    setPick(pickFrom(text, at, at + passage.length));
    setMessage(text.indexOf(passage, at + 1) >= 0 ? "The passage occurs more than once; the first occurrence is selected." : "");
  };
  const act = async (fn: () => Promise<unknown>) => {
    setError(null);
    try {
      await fn();
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["qual-ann", documentId] }),
        qc.invalidateQueries({ queryKey: ["qual-memos", documentId] }),
        qc.invalidateQueries({ queryKey: ["qual-analysis"] }),
      ]);
    } catch (e) {
      setError(e);
    }
  };
  const apply = () =>
    act(async () => {
      if (!pick || !codebook) return;
      await apiPost(`/documents/${documentId}/annotations`, { codebook_id: codebook.id, code_id: codeId, ...pick, memo });
      setPick(null);
      setMemo("");
      window.getSelection()?.removeAllRanges();
    });
  const review = (id: string, status: "approved" | "rejected" | "retracted") => act(() => apiPost(`/annotations/${id}/review`, { status }));
  const suggest = () =>
    act(async () => {
      const made = await apiPost<QualAnnotation[]>(`/documents/${documentId}/suggestions`, { codebook_id: codebook?.id, consent });
      setMessage(made.length ? `${made.length} ${made.length === 1 ? "suggestion" : "suggestions"} to review. Nothing counts until you approve it.` : "No new keyword matches.");
    });
  const label = (id: string) => {
    const a = byId.get(id);
    return a ? `${nameOf(a.code_id)}${a.status === "suggested" ? " (suggested)" : ""}` : "";
  };

  return (
    <div className="space-y-4">
      <Panel title={doc.data.name}>
        <p className="mb-2 flex flex-wrap items-center gap-2 text-[12px] text-ink-3">
          <Tag>version {doc.data.version_number}</Tag>
          {!doc.data.is_latest && <Tag tone="warn">older version</Tag>}
          {Object.entries(doc.data.attributes).map(([k, v]) => (
            <span key={k}>
              {k}: {String(v ?? "missing")}
            </span>
          ))}
        </p>
        {/* Only document text may be inside this element: offsets are measured from it. */}
        {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- required to scroll by keyboard (WCAG 2.1.1) */}
        <div ref={body} tabIndex={0} role="document" aria-label="Document text" className="max-h-[480px] overflow-auto whitespace-pre-wrap rounded border border-line p-3 text-[14px] leading-7 text-ink">
          {segments(text, shown).map((s, i) =>
            s.spans.length === 0 ? (
              <span key={i}>{s.text}</span>
            ) : (
              <mark
                key={i}
                title={s.spans.map(label).join("; ")}
                className={s.spans.some((id) => byId.get(id)?.status === "approved") ? "border-b-2 border-accent bg-accent-soft text-ink" : "border-b-2 border-dashed border-warn bg-transparent text-ink"}
              >
                {s.text}
              </mark>
            ),
          )}
        </div>
        <p className="mt-1 text-[11px] text-ink-3">Solid underline: approved code. Dashed: machine suggestion awaiting review.</p>
      </Panel>

      <Panel title="Code a passage">
        {!codebook ? (
          <p className="text-[13px] text-ink-3">Create a codebook first (Codebook tab).</p>
        ) : (
          <div className="space-y-2 text-[13px]">
            <p className="text-ink-2">Select text above, or enter the exact passage:</p>
            <div className="flex gap-2">
              <input aria-label="Exact passage" className={inputCls} value={passage} onChange={(e) => setPassage(e.target.value)} />
              <Button onClick={fromPassage} disabled={!passage}>
                Find
              </Button>
            </div>
            {pick && (
              <blockquote aria-label="Selected evidence" className="whitespace-pre-wrap border-l-2 border-accent pl-2">
                {pick.quote}
                <span className="block text-[11px] text-ink-3">
                  characters {pick.start}–{pick.end}
                </span>
              </blockquote>
            )}
            <div className="grid gap-2 sm:grid-cols-[1fr_1fr_auto]">
              <select aria-label="Code" className={inputCls} value={codeId} onChange={(e) => setCodeId(e.target.value)}>
                <option value="">Choose a code…</option>
                {codes.map((c) => (
                  <option key={c.id} value={c.id}>
                    {nameOf(c.id ?? "")}
                  </option>
                ))}
              </select>
              <input aria-label="Annotation memo" placeholder="Memo (optional)" className={inputCls} value={memo} maxLength={4000} onChange={(e) => setMemo(e.target.value)} />
              <Button variant="primary" disabled={!pick || !codes.some((c) => c.id === codeId)} onClick={apply}>
                Apply code
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-2 border-t border-line pt-2">
              <label className="flex items-center gap-1.5 text-[12px]">
                <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
                Allow machine suggestions (keyword rules from this codebook; runs on this computer only)
              </label>
              <Button disabled={!consent} onClick={suggest}>
                Suggest codes
              </Button>
            </div>
            {message && (
              <p role="status" className="text-ink-2">
                {message}
              </p>
            )}
          </div>
        )}
        {error != null && <ErrorNotice error={error} />}
      </Panel>

      <Panel title="Evidence in this document">
        {all.length === 0 ? (
          <p className="text-[13px] text-ink-3">No coded passages yet.</p>
        ) : (
          <ul aria-label="Evidence" className="divide-y divide-line">
            {all.map((a) => (
              <li key={a.id} className="flex items-start justify-between gap-3 py-2 text-[13px]">
                <div>
                  <p className="flex flex-wrap items-center gap-1.5 font-medium">
                    {nameOf(a.code_id)} <Tag tone={STATUS_TONE[a.status] ?? "neutral"}>{a.status}</Tag>
                    {a.origin === "machine" && <Tag>machine: {a.rule}</Tag>}
                  </p>
                  <p className="whitespace-pre-wrap text-ink-2">“{a.quote}”</p>
                  {a.memo && <p className="text-[12px] text-ink-3">{a.memo}</p>}
                </div>
                <div className="flex shrink-0 gap-1">
                  {a.status === "suggested" && (
                    <>
                      <Button onClick={() => review(a.id, "approved")}>Approve</Button>
                      <Button variant="ghost" onClick={() => review(a.id, "rejected")}>
                        Reject
                      </Button>
                    </>
                  )}
                  {a.status === "approved" && (
                    <Button variant="ghost" onClick={() => review(a.id, "retracted")}>
                      Retract
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </Panel>

      <Panel title="Document memos">
        <ul aria-label="Memos" className="mb-2 space-y-1 text-[13px]">
          {(memos.data ?? []).map((m) => (
            <li key={m.id} className="whitespace-pre-wrap">
              {m.text}
            </li>
          ))}
        </ul>
        <div className="flex gap-2">
          <input aria-label="New document memo" className={inputCls} value={docMemo} onChange={(e) => setDocMemo(e.target.value)} />
          <Button
            className="shrink-0"
            disabled={!docMemo.trim()}
            onClick={() =>
              act(async () => {
                await apiPost(`/projects/${projectId}/memos`, { text: docMemo, document_id: documentId });
                setDocMemo("");
              })
            }
          >
            Add memo
          </Button>
        </div>
      </Panel>
    </div>
  );
}
