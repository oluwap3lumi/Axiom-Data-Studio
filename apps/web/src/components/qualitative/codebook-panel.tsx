"use client";

// Codebook editor. Edits are a draft until saved; saving creates a new revision and earlier
// revisions stay readable. Codes are retired, never deleted, because evidence refers to them.
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button, ErrorNotice, Panel, ScrollArea, Tag } from "@/components/ui";
import { type QualCode, type QualCodebook, apiPost } from "@/lib/api/client";
import { formatDateTime } from "@/lib/format";

import { codePath, newCodeId } from "./codes";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";

export function NewCodebook({ projectId }: { projectId: string }) {
  const qc = useQueryClient();
  const [name, setName] = useState("");
  const [error, setError] = useState<unknown>(null);
  const create = async () => {
    setError(null);
    try {
      await apiPost(`/projects/${projectId}/codebooks`, { name });
      setName("");
      await qc.invalidateQueries({ queryKey: ["qual-books", projectId] });
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Panel title="New codebook">
      <div className="flex gap-2">
        <input aria-label="Codebook name" className={cls} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
        <Button variant="primary" disabled={!name.trim()} onClick={create}>
          Create
        </Button>
      </div>
      {error != null && <ErrorNotice error={error} />}
    </Panel>
  );
}

/** Mount with a key that includes the current revision so a new revision resets the draft. */
export function CodebookPanel({ projectId, book }: { projectId: string; book: QualCodebook }) {
  const qc = useQueryClient();
  const saved = book.snapshot.codes ?? [];
  const [codes, setCodes] = useState<QualCode[]>(saved);
  const [note, setNote] = useState("");
  const [name, setName] = useState("");
  const [parent, setParent] = useState("");
  const [error, setError] = useState<unknown>(null);
  const dirty = JSON.stringify(codes) !== JSON.stringify(saved);
  const patch = (id: string | undefined, p: Partial<QualCode>) => setCodes(codes.map((c) => (c.id === id ? { ...c, ...p } : c)));
  const save = async () => {
    setError(null);
    try {
      const clean = codes.map((c) => ({ ...c, keywords: (c.keywords ?? []).map((k) => k.trim()).filter(Boolean) }));
      await apiPost(`/codebooks/${book.id}/revisions`, { base_revision: book.current_revision, snapshot: { codes: clean }, note });
      await Promise.all([qc.invalidateQueries({ queryKey: ["qual-books", projectId] }), qc.invalidateQueries({ queryKey: ["qual-analysis"] })]);
    } catch (e) {
      setError(e);
    }
  };
  const exp = (format: string) => `/api/axiom/codebooks/${book.id}/export?format=${format}`;
  return (
    <div className="space-y-4">
      <Panel
        title={`${book.name} — revision ${book.current_revision}`}
        actions={
          <>
            <a className="text-[12px] text-accent hover:underline" href={exp("codebook_csv")} download>
              Codebook CSV
            </a>
            <a className="text-[12px] text-accent hover:underline" href={exp("codebook_json")} download>
              All revisions (JSON)
            </a>
          </>
        }
      >
        {codes.length === 0 && <p className="text-[13px] text-ink-3">No codes yet. Add the first one below.</p>}
        {codes.length > 0 && (
          <ScrollArea label="Codes, scrollable" className="overflow-x-auto">
            <table className="w-full min-w-[640px] text-left text-[12px]" aria-label="Codes">
              <thead className="text-ink-3">
                <tr>
                  <th scope="col">name</th>
                  <th scope="col">parent</th>
                  <th scope="col">definition</th>
                  <th scope="col">suggestion keywords (comma-separated)</th>
                  <th scope="col">retired</th>
                </tr>
              </thead>
              <tbody>
                {codes.map((c) => {
                  // Accessible names use the saved name so they stay stable while renaming.
                  const known = saved.find((s) => s.id === c.id)?.name ?? c.name;
                  return (
                    <tr key={c.id} className={c.retired ? "opacity-60" : ""}>
                      <td className="p-1">
                        <input aria-label={`Name of ${known}`} className={cls} value={c.name} onChange={(e) => patch(c.id, { name: e.target.value })} />
                      </td>
                      <td className="p-1">
                        <select aria-label={`Parent of ${known}`} className={cls} value={c.parent_id ?? ""} onChange={(e) => patch(c.id, { parent_id: e.target.value || null })}>
                          <option value="">(top level)</option>
                          {codes
                            .filter((o) => o.id !== c.id)
                            .map((o) => (
                              <option key={o.id} value={o.id}>
                                {codePath(codes, o.id ?? "")}
                              </option>
                            ))}
                        </select>
                      </td>
                      <td className="p-1">
                        <input aria-label={`Definition of ${known}`} className={cls} value={c.description ?? ""} onChange={(e) => patch(c.id, { description: e.target.value })} />
                      </td>
                      <td className="p-1">
                        <input aria-label={`Keywords of ${known}`} className={cls} value={(c.keywords ?? []).join(",")} onChange={(e) => patch(c.id, { keywords: e.target.value ? e.target.value.split(",") : [] })} />
                      </td>
                      <td className="p-1 text-center">
                        <input aria-label={`Retire ${known}`} type="checkbox" checked={c.retired ?? false} onChange={(e) => patch(c.id, { retired: e.target.checked })} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </ScrollArea>
        )}
        <div className="mt-3 grid gap-2 sm:grid-cols-[1fr_1fr_auto]">
          <input aria-label="New code name" placeholder="New code" className={cls} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          <select aria-label="New code parent" className={cls} value={parent} onChange={(e) => setParent(e.target.value)}>
            <option value="">(top level)</option>
            {codes.map((o) => (
              <option key={o.id} value={o.id}>
                {codePath(codes, o.id ?? "")}
              </option>
            ))}
          </select>
          <Button
            disabled={!name.trim()}
            onClick={() => {
              setCodes([...codes, { id: newCodeId(), name: name.trim(), parent_id: parent || null, description: "", keywords: [], retired: false }]);
              setName("");
            }}
          >
            Add code
          </Button>
        </div>
        <div className="mt-3 flex gap-2 border-t border-line pt-3">
          <input aria-label="Revision note" placeholder="Why this change? (optional)" className={cls} value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} />
          <Button variant="primary" className="shrink-0" disabled={!dirty} onClick={save}>
            Save as revision {book.current_revision + 1}
          </Button>
        </div>
        {error != null && <ErrorNotice error={error} />}
      </Panel>
      <Panel title="Revision history">
        <ol aria-label="Revisions" className="space-y-2 text-[13px]">
          {[...book.revisions].reverse().map((r) => (
            <li key={r.number}>
              <Tag>revision {r.number}</Tag> <span className="text-ink-3">{formatDateTime(r.created_at)}</span> {r.notes.join("; ")}
              {r.note && <span className="text-ink-2"> — {r.note}</span>}
            </li>
          ))}
        </ol>
      </Panel>
    </div>
  );
}
