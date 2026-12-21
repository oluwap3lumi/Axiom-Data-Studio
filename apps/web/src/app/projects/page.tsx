"use client";

import Link from "next/link";
import type { FormEvent } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel } from "@/components/ui";
import { useCreateProject, useProjects } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

// Uncontrolled inputs: text typed before hydration is kept (controlled inputs would be
// reset to their initial state when React takes over the server-rendered markup).
function CreateProjectForm() {
  const create = useCreateProject();

  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const form = e.currentTarget;
    const data = new FormData(form);
    const name = String(data.get("name") ?? "").trim();
    if (!name) return;
    const description = String(data.get("description") ?? "").trim();
    create.mutate({ name, description: description || null }, { onSuccess: () => form.reset() });
  };

  return (
    <Panel title="New project">
      <form onSubmit={submit} className="space-y-3" aria-label="Create project">
        <div>
          <label htmlFor="project-name" className="mb-1 block text-[12px] font-semibold text-ink-2">
            Name
          </label>
          <input
            id="project-name"
            required
            name="name"
            maxLength={120}
            className="h-8 w-full rounded-md border border-line-strong bg-surface px-2 text-ink"
            placeholder="e.g. Revenue review 2024"
          />
        </div>
        <div>
          <label htmlFor="project-description" className="mb-1 block text-[12px] font-semibold text-ink-2">
            Description <span className="font-normal text-ink-3">(optional)</span>
          </label>
          <textarea
            id="project-description"
            maxLength={2000}
            name="description"
            rows={3}
            className="w-full rounded-md border border-line-strong bg-surface px-2 py-1.5 text-ink"
          />
        </div>
        {create.error && <ErrorNotice error={create.error} />}
        <Button type="submit" variant="primary" disabled={create.isPending}>
          {create.isPending ? "Creating…" : "Create project"}
        </Button>
      </form>
    </Panel>
  );
}

export default function ProjectsPage() {
  const projects = useProjects();
  return (
    <>
      <PageHeader title="Projects" subtitle="Each project owns its datasets, immutable versions, runs and artifacts." />
      <div className="grid gap-5 lg:grid-cols-[1fr_340px]">
        <Panel title="All projects" bodyClassName="overflow-x-auto">
          {projects.isPending && <Loading />}
          {projects.error && (
            <div className="p-4">
              <ErrorNotice error={projects.error} onRetry={() => projects.refetch()} />
            </div>
          )}
          {projects.data && projects.data.items.length === 0 && (
            <EmptyState title="No projects yet">Create a project to import a CSV file and profile it.</EmptyState>
          )}
          {projects.data && projects.data.items.length > 0 && (
            <table className="data-table" aria-label="Projects">
              <thead>
                <tr>
                  <th scope="col">Name</th>
                  <th scope="col">Description</th>
                  <th scope="col">Created</th>
                </tr>
              </thead>
              <tbody>
                {projects.data.items.map((p) => (
                  <tr key={p.id}>
                    <td>
                      <Link href={`/projects/${p.id}`} className="font-semibold text-accent hover:underline">
                        {p.name}
                      </Link>
                    </td>
                    <td className="max-w-md truncate text-ink-2">{p.description ?? ""}</td>
                    <td className="num whitespace-nowrap text-ink-3">{formatDateTime(p.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
        <CreateProjectForm />
      </div>
    </>
  );
}
