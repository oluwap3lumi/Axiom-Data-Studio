"use client";

// Server mode, owners only: who can open this project and with which role, and the project's
// audit log (changes, downloads and refused requests; never data values).
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { type AuditEvent, type Member, type Page, type Role, apiGet, apiPost } from "@/lib/api/client";
import { useMe, useProject } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

const cls = "h-8 rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const ROLES: { value: Role; label: string }[] = [
  { value: "viewer", label: "Viewer: can open and download" },
  { value: "editor", label: "Editor: can also change and run" },
  { value: "owner", label: "Owner: can also manage members" },
];
const PAGE = 50;

export default function MembersPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const qc = useQueryClient();
  const me = useMe();
  const project = useProject(projectId);
  const members = useQuery({
    queryKey: ["members", projectId],
    queryFn: ({ signal }) => apiGet<Member[]>(`/projects/${projectId}/members`, { signal }),
    enabled: project.data?.role === "owner",
  });
  const [offset, setOffset] = useState(0);
  const audit = useQuery({
    queryKey: ["project-audit", projectId, offset],
    queryFn: ({ signal }) => apiGet<Page<AuditEvent>>(`/projects/${projectId}/audit?limit=${PAGE}&offset=${offset}`, { signal }),
    enabled: project.data?.role === "owner",
  });
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<Role>("viewer");
  const [error, setError] = useState<unknown>(null);

  const act = async (fn: () => Promise<Member[]>) => {
    setError(null);
    try {
      qc.setQueryData(["members", projectId], await fn());
      void qc.invalidateQueries({ queryKey: ["project-audit", projectId] });
    } catch (e) {
      setError(e);
    }
  };
  const add = () =>
    act(async () => {
      const out = await apiPost<Member[]>(`/projects/${projectId}/members`, { email, role });
      setEmail("");
      return out;
    });
  const change = (m: Member, next: Role) => act(() => apiPost<Member[]>(`/projects/${projectId}/members`, { email: m.email, role: next }));
  const remove = (m: Member) => act(() => apiPost<Member[]>(`/projects/${projectId}/members/remove`, { user_id: m.user_id }));

  const crumbs = [
    { href: "/projects", label: "Projects" },
    { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" },
  ];
  if (project.isLoading || me.isLoading) return <Loading />;
  if (project.error) return <ErrorNotice error={project.error} />;
  if (me.data?.mode !== "oidc") {
    return (
      <>
        <PageHeader title="Members & audit" crumbs={crumbs} />
        <EmptyState title="Local mode has one user">Members and roles apply when Axiom runs in server mode with sign-in.</EmptyState>
      </>
    );
  }
  if (project.data?.role !== "owner") {
    return (
      <>
        <PageHeader title="Members & audit" crumbs={crumbs} />
        <EmptyState title="Owners only">Only project owners can see members and the audit log.</EmptyState>
      </>
    );
  }
  return (
    <>
      <PageHeader title="Members & audit" subtitle="Who can open this project, and what happened in it." crumbs={crumbs} />
      <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <Panel title="Members">
          <form
            className="mb-4 flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              void add();
            }}
          >
            <div className="grid min-w-48 flex-1 gap-1 text-[12px] text-ink-2">
              <label htmlFor="member-email">E-mail address</label>
              <input id="member-email" type="email" required value={email} onChange={(e) => setEmail(e.target.value)} className={cls} autoComplete="off" />
            </div>
            <div className="grid gap-1 text-[12px] text-ink-2">
              <label htmlFor="member-role">Role</label>
              <select id="member-role" value={role} onChange={(e) => setRole(e.target.value as Role)} className={cls}>
                {ROLES.map((r) => (
                  <option key={r.value} value={r.value}>
                    {r.label}
                  </option>
                ))}
              </select>
            </div>
            <Button type="submit" variant="primary" disabled={!email}>
              Add or update
            </Button>
          </form>
          <p className="mb-3 text-[12px] text-ink-3">People must sign in once before they can be added, and their provider must have verified the address.</p>
          {error !== null && <ErrorNotice error={error} />}
          {members.isLoading && <Loading />}
          {members.error && <ErrorNotice error={members.error} />}
          <ul className="divide-y divide-line">
            {(members.data ?? []).map((m) => (
              <li key={m.user_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                <span className="min-w-0">
                  <span className="block truncate text-[13px] text-ink">{m.name || m.email}</span>
                  <span className="block truncate text-[12px] text-ink-3">{m.email}</span>
                </span>
                <span className="flex items-center gap-2">
                  <label className="sr-only" htmlFor={`role-${m.user_id}`}>
                    Role of {m.email}
                  </label>
                  <select id={`role-${m.user_id}`} value={m.role} onChange={(e) => void change(m, e.target.value as Role)} className={cls}>
                    {ROLES.map((r) => (
                      <option key={r.value} value={r.value}>
                        {r.value}
                      </option>
                    ))}
                  </select>
                  <Button variant="danger" onClick={() => void remove(m)} aria-label={`Remove ${m.email}`}>
                    Remove
                  </Button>
                </span>
              </li>
            ))}
          </ul>
        </Panel>
        <Panel
          title="Audit log"
          bodyClassName="overflow-x-auto p-0"
          actions={
            audit.data && (
              <span className="flex items-center gap-2 text-[12px] text-ink-3">
                {audit.data.total === 0 ? "0" : `${offset + 1}–${Math.min(offset + PAGE, audit.data.total)}`} of {audit.data.total}
                <Button onClick={() => setOffset(Math.max(0, offset - PAGE))} disabled={offset === 0}>
                  Newer
                </Button>
                <Button onClick={() => setOffset(offset + PAGE)} disabled={offset + PAGE >= audit.data.total}>
                  Older
                </Button>
              </span>
            )
          }
        >
          {audit.isLoading && <Loading />}
          {audit.error && <ErrorNotice error={audit.error} />}
          {audit.data && (
            <table className="w-full text-left text-[12px]">
              <caption className="sr-only">Audit events, newest first</caption>
              <thead className="border-b border-line text-ink-3">
                <tr>
                  <th scope="col" className="px-3 py-2 font-medium">When</th>
                  <th scope="col" className="px-3 py-2 font-medium">Who</th>
                  <th scope="col" className="px-3 py-2 font-medium">Action</th>
                  <th scope="col" className="px-3 py-2 font-medium">Outcome</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line">
                {audit.data.items.map((e) => (
                  <tr key={e.seq}>
                    <td className="whitespace-nowrap px-3 py-1.5 text-ink-2">{formatDateTime(e.at)}</td>
                    <td className="px-3 py-1.5 text-ink-2">{e.user ?? "—"}</td>
                    <td className="px-3 py-1.5 font-mono text-ink">{e.action}</td>
                    <td className="px-3 py-1.5">
                      <Tag tone={e.outcome === "ok" ? "neutral" : "warn"}>
                        {e.outcome} · {e.status}
                      </Tag>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
      </div>
    </>
  );
}
