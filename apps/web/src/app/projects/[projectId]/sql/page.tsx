"use client";

import { useParams } from "next/navigation";
import { type KeyboardEvent, useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Panel } from "@/components/ui";
import { type QueryRunOut, apiPost } from "@/lib/api/client";
import { useDatasets, useProject } from "@/lib/api/hooks";
import { cellText, formatCount } from "@/lib/format";

function aliasFor(name: string): string {
  const a = name.toLowerCase().replace(/[^a-z0-9_]+/g, "_").replace(/^[^a-z]+/, "").slice(0, 62);
  return a || "t";
}

export default function SqlPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const [chosen, setChosen] = useState<Record<string, string>>({}); // dataset id -> alias
  const [sql, setSql] = useState("SELECT * FROM ");
  const [result, setResult] = useState<QueryRunOut | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const run = async () => {
    const tables = Object.entries(chosen).flatMap(([id, alias]) => {
      const v = datasets.data?.items.find((d) => d.id === id)?.latest_version;
      return v ? [{ alias, dataset_version_id: v.id }] : [];
    });
    setBusy(true);
    setError(null);
    try {
      setResult(await apiPost<QueryRunOut>(`/projects/${projectId}/query-runs`, { sql, tables, max_rows: 1000 }));
    } catch (e) {
      setResult(null);
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      void run();
    }
  };

  return (
    <>
      <PageHeader
        crumbs={[{ href: "/projects", label: "Projects" }, { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
        title="SQL workspace"
        subtitle="Read-only SELECT queries over the latest version of selected datasets, run in an isolated, locked-down process."
      />
      <div className="grid gap-5 xl:grid-cols-[300px_1fr]">
        <Panel title="Tables">
          {datasets.data?.items.length === 0 && <p className="text-[12px] text-ink-3">Import a dataset first.</p>}
          <ul className="space-y-2 text-[12px]">
            {datasets.data?.items.map((d) => (
              <li key={d.id}>
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={d.id in chosen}
                    onChange={(e) =>
                      setChosen((c) =>
                        e.target.checked
                          ? { ...c, [d.id]: aliasFor(d.name) }
                          : Object.fromEntries(Object.entries(c).filter(([k]) => k !== d.id)),
                      )
                    }
                  />
                  <span className="font-semibold">{d.name}</span>
                  {d.latest_version && <span className="text-ink-3">v{d.latest_version.version_number}</span>}
                </label>
                {d.id in chosen && (
                  <label className="ml-6 mt-1 flex items-center gap-1 text-ink-2">
                    as
                    <input
                      aria-label={`Alias for ${d.name}`}
                      value={chosen[d.id]}
                      onChange={(e) => setChosen((c) => ({ ...c, [d.id]: e.target.value }))}
                      className="h-6 w-36 rounded border border-line-strong bg-surface px-1 font-mono text-ink"
                    />
                  </label>
                )}
              </li>
            ))}
          </ul>
          <p className="mt-3 text-[11px] leading-snug text-ink-3">
            Allowed: one SELECT (WITH, JOIN, GROUP BY, window functions, common functions). Blocked: writes, files, network,
            extensions, settings and metadata. Results are capped at 1,000 rows; queries time out after 30 s.
          </p>
        </Panel>
        <div className="space-y-4">
          <Panel
            title="Query"
            actions={
              <Button variant="primary" onClick={() => void run()} disabled={busy || Object.keys(chosen).length === 0}>
                {busy ? "Running…" : "Run (Ctrl+Enter)"}
              </Button>
            }
          >
            <textarea
              aria-label="SQL query"
              value={sql}
              onChange={(e) => setSql(e.target.value)}
              onKeyDown={onKey}
              rows={8}
              spellCheck={false}
              className="w-full rounded-md border border-line-strong bg-surface p-2 font-mono text-[13px] text-ink"
            />
          </Panel>
          {error !== null && <ErrorNotice error={error} />}
          {!result && error === null && <EmptyState title="No results yet">Choose tables, write a SELECT and run it.</EmptyState>}
          {result && (
            <Panel
              title={`Results · ${formatCount(result.row_count)} row${result.row_count === 1 ? "" : "s"}${result.truncated ? " (truncated)" : ""}`}
              bodyClassName="max-h-[520px] overflow-auto"
              actions={<span className="text-[11px] text-ink-3">{result.elapsed_ms} ms · run {result.run_id.slice(0, 8)}</span>}
            >
              <table className="data-table text-[12px]" aria-label="Query results">
                <thead>
                  <tr>
                    {result.columns.map((c, i) => (
                      <th key={`${c}-${i}`} scope="col">
                        {c} <span className="font-mono text-[10px] font-normal text-ink-3">{result.physical_types[i]}</span>
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {result.rows.map((r, i) => (
                    <tr key={i}>
                      {r.map((v, j) => (
                        <td key={j} className="num whitespace-nowrap">
                          {v === null ? <span className="null-cell">null</span> : cellText(v)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </Panel>
          )}
        </div>
      </div>
    </>
  );
}
