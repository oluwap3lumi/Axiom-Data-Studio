"use client";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import Link from "next/link";
import { useParams, usePathname } from "next/navigation";
import { type ReactNode, useState, useSyncExternalStore } from "react";

import { type Schemas, apiPost } from "@/lib/api/client";
import { useMe, useProject } from "@/lib/api/hooks";

export function Providers({ children }: { children: ReactNode }) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: { queries: { staleTime: 5_000, refetchOnWindowFocus: false } },
      }),
  );
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

type Theme = "light" | "dark";

function subscribeTheme(cb: () => void) {
  const obs = new MutationObserver(cb);
  obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  return () => obs.disconnect();
}

function ThemeToggle() {
  const theme = useSyncExternalStore<Theme>(
    subscribeTheme,
    () => (document.documentElement.dataset.theme === "dark" ? "dark" : "light"),
    () => "light",
  );
  const next: Theme = theme === "dark" ? "light" : "dark";
  return (
    <button
      type="button"
      onClick={() => {
        document.documentElement.dataset.theme = next;
        localStorage.setItem("axiom-theme", next);
      }}
      className="rounded-md border border-line px-2 py-1 text-[12px] text-ink-2 hover:bg-surface-2"
      aria-label={`Switch to ${next} theme`}
    >
      {theme === "dark" ? "Light theme" : "Dark theme"}
    </button>
  );
}

function NavLink({ href, children, active }: { href: string; children: ReactNode; active: boolean }) {
  return (
    <Link
      href={href}
      aria-current={active ? "page" : undefined}
      className={`block rounded-md px-3 py-1.5 text-[13px] ${active ? "bg-accent-soft font-semibold text-accent" : "text-ink-2 hover:bg-surface-2 hover:text-ink"}`}
    >
      {children}
    </Link>
  );
}

function ProjectNav({ projectId, pathname, serverMode }: { projectId: string; pathname: string; serverMode: boolean }) {
  const project = useProject(projectId);
  const catalog = `/projects/${projectId}`;
  return (
    <div className="mt-2 md:mt-5">
      <p className="truncate px-3 text-[11px] font-semibold uppercase tracking-wider text-ink-3" title={project.data?.name}>
        {project.data?.name ?? "Project"}
      </p>
      <nav aria-label="Project" className="mt-1 flex flex-wrap gap-0.5 md:block md:space-y-0.5">
        <NavLink href={catalog} active={pathname === catalog || pathname.startsWith(`${catalog}/datasets`)}>
          Data catalog
        </NavLink>
        <NavLink href={`${catalog}/workflows`} active={pathname.startsWith(`${catalog}/workflows`)}>
          Workflows
        </NavLink>
        <NavLink href={`${catalog}/lab`} active={pathname.startsWith(`${catalog}/lab`)}>
          Statistics
        </NavLink>
        <NavLink href={`${catalog}/models`} active={pathname.startsWith(`${catalog}/models`)}>
          Models
        </NavLink>
        <NavLink href={`${catalog}/causal`} active={pathname.startsWith(`${catalog}/causal`)}>
          Causal
        </NavLink>
        <NavLink href={`${catalog}/mechanistic`} active={pathname.startsWith(`${catalog}/mechanistic`)}>
          Mechanistic
        </NavLink>
        <NavLink href={`${catalog}/qualitative`} active={pathname.startsWith(`${catalog}/qualitative`)}>
          Qualitative
        </NavLink>
        <NavLink href={`${catalog}/decisions`} active={pathname.startsWith(`${catalog}/decisions`)}>
          Decision Lab
        </NavLink>
        <NavLink href={`${catalog}/reports`} active={pathname.startsWith(`${catalog}/reports`)}>
          Reports
        </NavLink>
        <NavLink href={`${catalog}/schedules`} active={pathname.startsWith(`${catalog}/schedules`)}>
          Schedules
        </NavLink>
        <NavLink href={`${catalog}/connections`} active={pathname.startsWith(`${catalog}/connections`)}>
          Connections
        </NavLink>
        <NavLink href={`${catalog}/sql`} active={pathname.startsWith(`${catalog}/sql`)}>
          SQL
        </NavLink>
        <NavLink href={`${catalog}/copilot`} active={pathname.startsWith(`${catalog}/copilot`)}>
          Copilot
        </NavLink>
        {project.data?.role === "owner" && serverMode && (
          <NavLink href={`${catalog}/members`} active={pathname.startsWith(`${catalog}/members`)}>
            Members &amp; audit
          </NavLink>
        )}
      </nav>
    </div>
  );
}

type SignedOut = Schemas["SignedOut"];

function Account() {
  const me = useMe();
  const [busy, setBusy] = useState(false);
  if (me.data?.mode !== "oidc") {
    return <p className="text-[11px] leading-snug text-ink-3">Local workspace · loopback only</p>;
  }
  // ADR-022: Axiom's session ends first; then the identity provider's sign-out page, when it
  // has one, so the provider does not sign the person straight back in.
  const signOut = async (everywhere: boolean) => {
    setBusy(true);
    let next = "/sign-in?signed_out=1";
    try {
      const out = await apiPost<SignedOut>("/auth/logout", { everywhere });
      if (out.provider_logout_url && /^https?:\/\//.test(out.provider_logout_url)) next = out.provider_logout_url;
    } finally {
      window.location.assign(next);
    }
  };
  return (
    <div className="min-w-0 space-y-1">
      <p className="truncate text-[12px] text-ink-2" title={me.data.user.email ?? undefined}>
        Signed in as <span className="font-medium text-ink">{me.data.user.name || me.data.user.email}</span>
      </p>
      <div className="flex flex-wrap gap-1">
        <button type="button" onClick={() => void signOut(false)} disabled={busy} className="rounded-md border border-line px-2 py-1 text-[12px] text-ink-2 hover:bg-surface-2">
          Sign out
        </button>
        <button
          type="button"
          onClick={() => void signOut(true)}
          disabled={busy}
          title="End your Axiom sessions on every device"
          className="rounded-md px-2 py-1 text-[12px] text-ink-3 underline hover:text-ink-2"
        >
          Sign out everywhere
        </button>
      </div>
    </div>
  );
}

function ViewerBanner({ projectId }: { projectId: string }) {
  const project = useProject(projectId);
  if (project.data?.role !== "viewer") return null;
  return (
    <p role="status" className="mb-4 rounded-md border border-line bg-surface-2 px-3 py-2 text-[13px] text-ink-2">
      You can view this project but not change it. Ask an owner for the editor role to make changes.
    </p>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const params = useParams<{ projectId?: string }>();
  const me = useMe();
  if (pathname.startsWith("/sign-in")) {
    return (
      <main id="main" className="min-h-screen px-4 py-10">
        {children}
      </main>
    );
  }
  return (
    <div className="min-h-screen md:flex">
      <a href="#main" className="sr-only focus:not-sr-only focus:absolute focus:left-2 focus:top-2 focus:z-50 focus:rounded focus:bg-surface focus:px-3 focus:py-2">
        Skip to content
      </a>
      {/* A side bar on wide windows; a top bar on narrow or zoomed-in ones, so content keeps its width. */}
      <aside className="border-b border-line bg-surface px-2 py-3 md:sticky md:top-0 md:flex md:h-screen md:w-56 md:shrink-0 md:flex-col md:overflow-y-auto md:border-b-0 md:border-r">
        <Link href="/projects" className="flex items-center gap-2 px-3 pb-3">
          <span aria-hidden className="grid h-6 w-6 place-items-center rounded bg-accent font-mono text-[12px] font-bold text-accent-ink">
            Ax
          </span>
          <span className="leading-tight">
            <span className="block text-[13px] font-semibold text-ink">Axiom</span>
            <span className="block text-[11px] text-ink-3">Data Studio</span>
          </span>
        </Link>
        <nav aria-label="Workspace" className="space-y-0.5">
          <NavLink href="/projects" active={pathname === "/projects"}>
            Projects
          </NavLink>
        </nav>
        {params.projectId && <ProjectNav projectId={params.projectId} pathname={pathname} serverMode={me.data?.mode === "oidc"} />}
        <div className="mt-2 flex items-center justify-between gap-2 px-3 md:mt-auto md:block md:space-y-2">
          <Account />
          <ThemeToggle />
        </div>
      </aside>
      <main id="main" className="min-w-0 flex-1 px-4 py-5 md:px-6">
        {params.projectId && <ViewerBanner projectId={params.projectId} />}
        {children}
      </main>
    </div>
  );
}

export function PageHeader({ title, subtitle, actions, crumbs }: { title: ReactNode; subtitle?: ReactNode; actions?: ReactNode; crumbs?: { href: string; label: string }[] }) {
  return (
    <header className="mb-5">
      {crumbs && (
        <nav aria-label="Breadcrumb" className="mb-1 text-[12px] text-ink-3">
          {crumbs.map((c, i) => (
            <span key={c.href}>
              {i > 0 && <span aria-hidden> / </span>}
              <Link href={c.href} className="hover:text-ink hover:underline">
                {c.label}
              </Link>
            </span>
          ))}
        </nav>
      )}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h1 className="truncate text-[20px] font-semibold tracking-tight text-ink">{title}</h1>
          {subtitle && <div className="mt-0.5 text-[13px] text-ink-3">{subtitle}</div>}
        </div>
        {actions && <div className="flex items-center gap-2">{actions}</div>}
      </div>
    </header>
  );
}
