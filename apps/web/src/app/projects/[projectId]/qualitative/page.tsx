"use client";

// Qualitative workspace: immutable documents, a hierarchical codebook with revisions, exact
// evidence spans, memos, analysis of approved codes and joins to structured data.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useState } from "react";

import { AnalysisPanel } from "@/components/qualitative/analysis-panel";
import { CodebookPanel, NewCodebook } from "@/components/qualitative/codebook-panel";
import { Reader } from "@/components/qualitative/reader";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, Tabs } from "@/components/ui";
import { type Page, type QualCodebook, type QualDocument, type QualImportReport, apiGet, apiPost } from "@/lib/api/client";
import { useDatasets, useProject } from "@/lib/api/hooks";

type Tab = "code" | "codebook" | "analysis";
const cls = "mt-1 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const PAGE = 50;

export default function QualitativePage() {
  const { projectId } = useParams<{ projectId: string }>();
  const qc = useQueryClient();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const [offset, setOffset] = useState(0);
  const docs = useQuery({ queryKey: ["qual-docs", projectId, offset], queryFn: ({ signal }) => apiGet<Page<QualDocument>>(`/projects/${projectId}/documents?limit=${PAGE}&offset=${offset}`, { signal }) });
  const books = useQuery({ queryKey: ["qual-books", projectId], queryFn: ({ signal }) => apiGet<QualCodebook[]>(`/projects/${projectId}/codebooks`, { signal }) });
  const [tab, setTab] = useState<Tab>("code");
  const [docId, setDocId] = useState<string | null>(null);
  const [bookId, setBookId] = useState("");
  const [source, setSource] = useState<"text" | "dataset">("text");
  const [docKey, setDocKey] = useState("");
  const [text, setText] = useState("");
  const [datasetId, setDatasetId] = useState("");
  const [textCol, setTextCol] = useState("");
  const [idCol, setIdCol] = useState("");
  const [attrs, setAttrs] = useState<string[]>([]);
  const [message, setMessage] = useState("");
  const [error, setError] = useState<unknown>(null);

  const items = docs.data?.items ?? [];
  const total = docs.data?.total ?? 0;
  const shownDoc = docId ?? items[0]?.id ?? null;
  const book = books.data?.find((b) => b.id === bookId) ?? books.data?.[0];
  const dataset = datasets.data?.items.find((d) => d.id === datasetId);
  const columns = dataset?.latest_version?.dataset_schema.columns ?? [];
  const attributes = [...new Set(items.flatMap((d) => Object.keys(d.attributes)))].sort();

  const importDocs = async () => {
    setError(null);
    setMessage("");
    try {
      if (source === "text") {
        const d = await apiPost<QualDocument>(`/projects/${projectId}/documents`, { name: docKey, external_id: docKey, text });
        setDocId(d.id);
        setMessage(`Saved '${d.name}' (version ${d.version_number}).`);
        setText("");
        setDocKey("");
      } else {
        const r = await apiPost<QualImportReport>(`/projects/${projectId}/documents/from-dataset`, { dataset_version_id: dataset?.latest_version?.id, text_column: textCol, id_column: idCol, attribute_columns: attrs });
        setDocId(null);
        setMessage(`${r.created} documents created, ${r.new_versions} new versions, ${r.unchanged} unchanged, ${r.skipped_empty} rows skipped (empty text).`);
      }
      await Promise.all([qc.invalidateQueries({ queryKey: ["qual-docs", projectId] }), qc.invalidateQueries({ queryKey: ["qual-analysis"] })]);
    } catch (e) {
      setError(e);
    }
  };
  const readFile = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    try {
      // fatal: refuse files that are not UTF-8 instead of silently replacing characters
      setText(new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()));
      setDocKey(file.name.replace(/\.txt$/i, ""));
    } catch {
      setError(new Error("This file is not UTF-8 text. Save it as UTF-8 and try again."));
    }
  };
  const ready = source === "text" ? Boolean(docKey.trim() && text) : Boolean(dataset?.latest_version && textCol && idCol);

  return (
    <div className="space-y-4">
      <PageHeader
        title="Qualitative analysis"
        subtitle="Code interviews and open answers. Every code points to the exact words it came from, and the original text never changes."
        crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
      />
      <div className="flex flex-wrap items-end justify-between gap-3">
        <Tabs<Tab>
          label="Qualitative views"
          active={tab}
          onChange={setTab}
          tabs={[
            { id: "code", label: "Documents and coding" },
            { id: "codebook", label: "Codebook" },
            { id: "analysis", label: "Analysis" },
          ]}
        />
        {(books.data?.length ?? 0) > 1 && (
          <label className="text-[12px] text-ink-2">
            Codebook
            <select aria-label="Active codebook" className={cls} value={book?.id ?? ""} onChange={(e) => setBookId(e.target.value)}>
              {books.data?.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.name}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      {books.error && <ErrorNotice error={books.error} />}
      {docs.error && <ErrorNotice error={docs.error} />}

      {tab === "code" && (
        <div className="grid gap-4 xl:grid-cols-[360px_minmax(0,1fr)]">
          <div className="space-y-4">
            <Panel title={`Documents (${total})`} bodyClassName="p-0">
              {docs.isLoading ? (
                <Loading />
              ) : items.length === 0 ? (
                <p className="p-4 text-[13px] text-ink-3">No documents yet.</p>
              ) : (
                <ul aria-label="Documents" className="max-h-80 divide-y divide-line overflow-auto">
                  {items.map((d) => (
                    <li key={d.id}>
                      <button type="button" aria-current={shownDoc === d.id} onClick={() => setDocId(d.id)} className={`w-full px-4 py-2 text-left text-[13px] hover:bg-surface-2 ${shownDoc === d.id ? "bg-accent-soft/40" : ""}`}>
                        {d.name}{" "}
                        <span className="text-[11px] text-ink-3">
                          v{d.version_number} · {d.char_length.toLocaleString()} characters
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              {total > PAGE && (
                <div className="flex items-center justify-between border-t border-line p-2 text-[12px]">
                  <Button disabled={offset === 0} onClick={() => setOffset(offset - PAGE)}>
                    Previous
                  </Button>
                  <span>
                    {offset + 1}–{Math.min(offset + PAGE, total)}
                  </span>
                  <Button disabled={offset + PAGE >= total} onClick={() => setOffset(offset + PAGE)}>
                    Next
                  </Button>
                </div>
              )}
            </Panel>
            <Panel title="Add documents">
              <div className="space-y-2 text-[13px]">
                <label className="block">
                  Source
                  <select aria-label="Document source" className={cls} value={source} onChange={(e) => setSource(e.target.value as "text" | "dataset")}>
                    <option value="text">Text (paste or .txt file)</option>
                    <option value="dataset">A dataset with one answer per row</option>
                  </select>
                </label>
                {source === "text" ? (
                  <>
                    <input type="file" accept=".txt,text/plain" aria-label="Text file" className="text-[12px]" onChange={(e) => void readFile(e.target.files?.[0])} />
                    <label className="block">
                      Respondent or source id
                      <input aria-label="Document id" className={cls} value={docKey} maxLength={200} onChange={(e) => setDocKey(e.target.value)} />
                    </label>
                    <label className="block">
                      Text
                      <textarea aria-label="Document content" rows={6} className="mt-1 w-full rounded border border-line-strong bg-surface p-2 text-[13px] text-ink" value={text} onChange={(e) => setText(e.target.value)} />
                    </label>
                  </>
                ) : (
                  <>
                    <label className="block">
                      Dataset
                      <select aria-label="Source dataset" className={cls} value={datasetId} onChange={(e) => (setDatasetId(e.target.value), setTextCol(""), setIdCol(""), setAttrs([]))}>
                        <option value="">Dataset…</option>
                        {datasets.data?.items.map((d) => (
                          <option key={d.id} value={d.id}>
                            {d.name}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      Column with the text
                      <select aria-label="Text column" className={cls} value={textCol} onChange={(e) => setTextCol(e.target.value)}>
                        <option value="">Text column…</option>
                        {columns
                          .filter((c) => c.logical_type === "string")
                          .map((c) => (
                            <option key={c.name}>{c.name}</option>
                          ))}
                      </select>
                    </label>
                    <label className="block">
                      Column with the respondent id
                      <select aria-label="Respondent id column" className={cls} value={idCol} onChange={(e) => setIdCol(e.target.value)}>
                        <option value="">Respondent id column…</option>
                        {columns.map((c) => (
                          <option key={c.name}>{c.name}</option>
                        ))}
                      </select>
                    </label>
                    <fieldset>
                      <legend className="text-[12px] text-ink-2">Attributes for comparison (optional)</legend>
                      <div className="flex flex-wrap gap-x-3">
                        {columns
                          .filter((c) => c.name !== textCol && c.name !== idCol)
                          .map((c) => (
                            <label key={c.name} className="flex items-center gap-1 text-[12px]">
                              <input type="checkbox" checked={attrs.includes(c.name)} onChange={(e) => setAttrs(e.target.checked ? [...attrs, c.name] : attrs.filter((x) => x !== c.name))} />
                              {c.name}
                            </label>
                          ))}
                      </div>
                    </fieldset>
                  </>
                )}
                <Button variant="primary" disabled={!ready} onClick={importDocs}>
                  Add documents
                </Button>
                <p className="text-[11px] text-ink-3">Adding the same id with different text creates a new version. Existing codes stay on the version they were made on.</p>
                {message && <p role="status">{message}</p>}
                {error != null && <ErrorNotice error={error} />}
              </div>
            </Panel>
          </div>
          {shownDoc ? <Reader key={shownDoc} projectId={projectId} documentId={shownDoc} codebook={book} /> : <EmptyState title="Nothing to read yet">Add a document to start coding.</EmptyState>}
        </div>
      )}
      {tab === "codebook" && (
        <div className="space-y-4">
          {book && <CodebookPanel key={`${book.id}-${book.current_revision}`} projectId={projectId} book={book} />}
          <NewCodebook projectId={projectId} />
        </div>
      )}
      {tab === "analysis" &&
        (book ? (
          <AnalysisPanel key={book.id} projectId={projectId} book={book} attributes={attributes} datasets={datasets.data?.items ?? []} />
        ) : (
          <EmptyState title="No codebook yet">Create a codebook and code some passages first.</EmptyState>
        ))}
    </div>
  );
}
