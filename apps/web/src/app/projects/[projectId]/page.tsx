"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";

import { ImportWizard } from "@/components/import-wizard";
import { JobsPanel } from "@/components/jobs-panel";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { useDatasets, useProject } from "@/lib/api/hooks";
import { formatCount, formatDateTime } from "@/lib/format";

export default function ProjectPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const datasets = useDatasets(projectId);
  const [importing, setImporting] = useState(false);

  if (project.error) return <ErrorNotice error={project.error} onRetry={() => project.refetch()} />;

  return (
    <>
      <PageHeader
        crumbs={[{ href: "/projects", label: "Projects" }]}
        title={project.data?.name ?? "…"}
        subtitle={project.data?.description ?? "Data catalog"}
        actions={
          !importing && (
            <Button variant="primary" onClick={() => setImporting(true)}>
              Import data
            </Button>
          )
        }
      />
      <div className="space-y-5">
        {importing && <ImportWizard projectId={projectId} onClose={() => setImporting(false)} />}
        <Panel title="Data catalog" bodyClassName="overflow-x-auto">
          {datasets.isPending && <Loading />}
          {datasets.error && (
            <div className="p-4">
              <ErrorNotice error={datasets.error} onRetry={() => datasets.refetch()} />
            </div>
          )}
          {datasets.data && datasets.data.items.length === 0 && (
            <EmptyState title="No datasets in this project">
              Import a CSV, XLSX or Parquet file. Axiom keeps the original bytes, validates every row against the schema you confirm and
              creates an immutable Parquet snapshot.
            </EmptyState>
          )}
          {datasets.data && datasets.data.items.length > 0 && (
            <table className="data-table" aria-label="Datasets">
              <thead>
                <tr>
                  <th scope="col">Dataset</th>
                  <th scope="col">Latest version</th>
                  <th scope="col" className="r">
                    Rows
                  </th>
                  <th scope="col" className="r">
                    Columns
                  </th>
                  <th scope="col" className="r">
                    Rejected lines
                  </th>
                  <th scope="col">Source</th>
                  <th scope="col">Created</th>
                </tr>
              </thead>
              <tbody>
                {datasets.data.items.map((d) => {
                  const v = d.latest_version;
                  return (
                    <tr key={d.id}>
                      <td>
                        <Link href={`/projects/${projectId}/datasets/${d.id}`} className="font-semibold text-accent hover:underline">
                          {d.name}
                        </Link>
                      </td>
                      <td>{v ? <Tag>v{v.version_number}</Tag> : <span className="text-ink-3">none</span>}</td>
                      <td className="num r">{v ? formatCount(v.row_count) : "—"}</td>
                      <td className="num r">{v ? v.dataset_schema.columns.length : "—"}</td>
                      <td className={`num r ${v && v.rejected_line_count > 0 ? "font-semibold text-warn" : ""}`}>
                        {v ? formatCount(v.rejected_line_count) : "—"}
                      </td>
                      <td className="max-w-[200px] truncate text-ink-2">{v?.source_display_name ?? ""}</td>
                      <td className="num whitespace-nowrap text-ink-3">{v ? formatDateTime(v.created_at) : ""}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </Panel>
        <JobsPanel projectId={projectId} />
      </div>
    </>
  );
}
