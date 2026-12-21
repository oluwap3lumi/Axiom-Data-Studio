"use client";

// Counts over approved evidence on the latest document versions. What is left out
// (suggestions, retired codes, older versions) is always stated next to the numbers.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { Button, ErrorNotice, Loading, Panel, ScrollArea } from "@/components/ui";
import { type Dataset, type QualAnalysis, type QualCodebook, type QualMixed, apiGet, apiPost } from "@/lib/api/client";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const EXCLUDED: Record<string, string> = {
  suggested_not_reviewed: "unreviewed machine suggestion(s)",
  approved_on_older_document_versions: "approved passage(s) on older document versions",
  approved_on_retired_codes: "approved passage(s) on retired codes",
};

export function AnalysisPanel({ projectId, book, attributes, datasets }: { projectId: string; book: QualCodebook; attributes: string[]; datasets: Dataset[] }) {
  const qc = useQueryClient();
  const [unit, setUnit] = useState("document");
  const [attribute, setAttribute] = useState("");
  const [datasetId, setDatasetId] = useState("");
  const [key, setKey] = useState("");
  const [mixed, setMixed] = useState<QualMixed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const q = useQuery({
    queryKey: ["qual-analysis", book.id, unit, attribute],
    queryFn: ({ signal }) => apiGet<QualAnalysis>(`/codebooks/${book.id}/analysis?unit=${unit}${attribute ? `&attribute=${encodeURIComponent(attribute)}` : ""}`, { signal }),
  });
  const dataset = datasets.find((d) => d.id === datasetId);
  const join = async () => {
    if (!dataset?.latest_version) return;
    setError(null);
    setMixed(null);
    try {
      setMixed(await apiPost<QualMixed>(`/codebooks/${book.id}/mixed-join`, { dataset_version_id: dataset.latest_version.id, key_column: key }));
      await qc.invalidateQueries({ queryKey: ["datasets", projectId] });
    } catch (e) {
      setError(e);
    }
  };
  if (q.error) return <ErrorNotice error={q.error} />;
  const a = q.data;
  const exp = (format: string, include: string) => `/api/axiom/codebooks/${book.id}/export?format=${format}&include=${include}`;
  const left = Object.entries(a?.excluded ?? {}).filter(([, n]) => n > 0);
  return (
    <div className="space-y-4">
      <Panel
        title="Code co-occurrence"
        actions={
          <>
            <a className="text-[12px] text-accent hover:underline" href={exp("annotations_csv", "approved")} download>
              Approved evidence CSV
            </a>
            <a className="text-[12px] text-accent hover:underline" href={exp("annotations_json", "all")} download>
              All statuses (JSON)
            </a>
          </>
        }
      >
        {!a ? (
          <Loading />
        ) : (
          <div className="space-y-2">
            <label className="flex items-center gap-2 text-[13px]">
              Count
              <select aria-label="Co-occurrence unit" className="h-8 rounded border border-line-strong bg-surface px-2" value={unit} onChange={(e) => setUnit(e.target.value)}>
                <option value="document">documents containing both codes</option>
                <option value="overlap">overlapping passages</option>
              </select>
            </label>
            <ScrollArea label="Co-occurrence, scrollable" className="overflow-x-auto">
              <table className="text-[12px]" aria-label="Co-occurrence matrix">
                <thead>
                  <tr>
                    <th scope="col" className="p-1 text-left">
                      code
                    </th>
                    {a.codes.map((c) => (
                      <th key={c.id} scope="col" className="p-1 px-3 text-right font-normal text-ink-2">
                        {c.path}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {a.codes.map((c, i) => (
                    <tr key={c.id} className="border-t border-line">
                      <th scope="row" className="p-1 pr-4 text-left font-normal">
                        {c.path}
                      </th>
                      {(a.matrix[i] ?? []).map((n, j) => (
                        <td key={j} className={`p-1 px-3 text-right tabular-nums ${i === j ? "bg-surface-2 font-semibold" : ""}`}>
                          {n}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </ScrollArea>
            <p className="text-[12px] text-ink-3">
              Shaded diagonal: {unit === "document" ? "documents with the code" : "passages with the code"}. Based on {a.approved_annotations} approved passages in {a.documents} documents (latest versions).
            </p>
            {left.length > 0 && <p className="text-[12px] text-warn">Not counted: {left.map(([k, n]) => `${n} ${EXCLUDED[k] ?? k}`).join("; ")}.</p>}
          </div>
        )}
      </Panel>

      <Panel title="Codes by respondent attribute">
        <select aria-label="Attribute" className={cls} value={attribute} onChange={(e) => setAttribute(e.target.value)}>
          <option value="">{attributes.length ? "Choose an attribute…" : "The documents have no attributes"}</option>
          {attributes.map((x) => (
            <option key={x}>{x}</option>
          ))}
        </select>
        {a && a.levels.length > 0 && (
          <div className="mt-2">
          <ScrollArea label="Codes by attribute, scrollable" className="overflow-x-auto">
            <table className="text-[12px]" aria-label="Codes by attribute">
              <thead>
                <tr>
                  <th scope="col" className="p-1 text-left">
                    code
                  </th>
                  {a.levels.map((l) => (
                    <th key={l} scope="col" className="p-1 px-3 text-right font-normal text-ink-2">
                      {l}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {a.crosstab.map((row) => (
                  <tr key={String(row[0])} className="border-t border-line">
                    <th scope="row" className="p-1 pr-4 text-left font-normal">
                      {a.codes.find((c) => c.id === row[0])?.path ?? "documents (total)"}
                    </th>
                    {a.levels.map((l, i) => {
                      const share = row[2 + 2 * i];
                      return (
                        <td key={l} className="p-1 px-3 text-right tabular-nums">
                          {String(row[1 + 2 * i])}
                          {typeof share === "number" && ` (${(share * 100).toFixed(0)}%)`}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </ScrollArea>
            <p className="mt-1 text-[12px] text-ink-3">Documents with the code, and their share of that group&apos;s documents. Descriptive only: interviewees are rarely a random sample.</p>
          </div>
        )}
      </Panel>

      <Panel title="Join codes to a dataset">
        <p className="mb-2 text-[13px] text-ink-2">Adds one count column per code to a dataset, matched on the respondent id. Every dataset row is kept, and unmatched ids are listed.</p>
        <div className="grid gap-2 sm:grid-cols-[1fr_1fr_auto]">
          <select aria-label="Structured dataset" className={cls} value={datasetId} onChange={(e) => (setDatasetId(e.target.value), setKey(""))}>
            <option value="">Dataset…</option>
            {datasets.map((d) => (
              <option key={d.id} value={d.id}>
                {d.name}
              </option>
            ))}
          </select>
          <select aria-label="Join key column" className={cls} value={key} onChange={(e) => setKey(e.target.value)}>
            <option value="">Respondent id column…</option>
            {(dataset?.latest_version?.dataset_schema.columns ?? []).map((c) => (
              <option key={c.name}>{c.name}</option>
            ))}
          </select>
          <Button variant="primary" disabled={!dataset || !key} onClick={join}>
            Join
          </Button>
        </div>
        {error != null && <ErrorNotice error={error} />}
        {mixed && (
          <div role="status" aria-label="Join report" className="mt-3 space-y-1 text-[13px]">
            <p>
              {mixed.report.matched_documents} of {mixed.report.documents} documents matched; {mixed.report.dataset_rows_without_documents} of {mixed.report.dataset_rows} dataset rows have no document (their counts are empty, not zero).
            </p>
            {mixed.report.unmatched_documents_total > 0 && <p className="text-warn">Documents without a dataset row: {mixed.report.unmatched_documents.join(", ")}</p>}
            <Link className="text-accent hover:underline" href={`/projects/${projectId}/datasets/${mixed.dataset_id}`}>
              Open the joined dataset
            </Link>
          </div>
        )}
      </Panel>
    </div>
  );
}
