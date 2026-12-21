"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useParams } from "next/navigation";
import { type FormEvent, useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { type WorkflowOut, apiPost } from "@/lib/api/client";
import { useProject, useWorkflows } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

export default function WorkflowsPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const project = useProject(projectId);
  const workflows = useWorkflows(projectId);
  const qc = useQueryClient();
  const [name, setName] = useState("");
  const [error, setError] = useState<unknown>(null);

  const create = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    try {
      await apiPost<WorkflowOut>(`/projects/${projectId}/workflows`, { name });
      setName("");
      void qc.invalidateQueries({ queryKey: ["workflows", projectId] });
    } catch (err) {
      setError(err);
    }
  };

  return (
    <>
      <PageHeader
        crumbs={[{ href: "/projects", label: "Projects" }, { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]}
        title="Workflows"
        subtitle="Typed, versioned analytical graphs. Runs execute immutable revisions with pinned dataset versions."
      />
      <div className="grid gap-5 lg:grid-cols-[1fr_320px]">
        <Panel title="All workflows" bodyClassName="overflow-x-auto">
          {workflows.isPending && <Loading />}
          {workflows.error && <div className="p-4"><ErrorNotice error={workflows.error} /></div>}
          {workflows.data?.items.length === 0 && <EmptyState title="No workflows yet">Create one, then add datasets and transformations on the canvas.</EmptyState>}
          {workflows.data && workflows.data.items.length > 0 && (
            <table className="data-table" aria-label="Workflows">
              <thead>
                <tr>
                  <th scope="col">Name</th>
                  <th scope="col">Latest revision</th>
                  <th scope="col">Nodes (draft)</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                {workflows.data.items.map((w) => (
                  <tr key={w.id}>
                    <td>
                      <Link className="font-semibold text-accent hover:underline" href={`/projects/${projectId}/workflows/${w.id}`}>
                        {w.name}
                      </Link>
                    </td>
                    <td>{w.latest_revision ? <Tag>v{w.latest_revision.version_number}</Tag> : <span className="text-ink-3">none</span>}</td>
                    <td className="num">{(w.draft.graph.nodes ?? []).length}</td>
                    <td className="num text-ink-3">{formatDateTime(w.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
        <Panel title="New workflow">
          <form onSubmit={create} className="space-y-3">
            <label className="block text-[12px] font-semibold text-ink-2">
              Name
              <input required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} className="mt-1 block h-8 w-full rounded-md border border-line-strong bg-surface px-2 font-normal text-ink" />
            </label>
            {error !== null && <ErrorNotice error={error} />}
            <Button type="submit" variant="primary" disabled={!name.trim()}>
              Create workflow
            </Button>
          </form>
        </Panel>
      </div>
    </>
  );
}
