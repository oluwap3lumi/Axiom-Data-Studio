"use client";

// Read-only connectors (P8.4): stored secrets (write-only), database and REST connections with
// their health, and dataset sources that load a table or an API into new dataset versions.
// Everything here runs as runner jobs; nothing connects from the browser.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useParams } from "next/navigation";
import { type ReactNode, useEffect, useRef, useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Panel, StateBadge, Tag } from "@/components/ui";
import { type ConnectionOut, type DatasetSourceOut, type Job, type SecretOut, TERMINAL_JOB_STATES, apiGet, apiPost } from "@/lib/api/client";
import { useJob, useProject } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
type Kind = "postgresql" | "sqlserver" | "rest";
const KIND_LABEL: Record<string, string> = { postgresql: "PostgreSQL", sqlserver: "SQL Server", rest: "REST API" };
const DEFAULT_PORT: Record<string, string> = { postgresql: "5432", sqlserver: "1433" };

function Field({ id, label, children, hint }: { id: string; label: string; children: ReactNode; hint?: string }) {
  return (
    <div className="grid gap-1 text-[12px] text-ink-2">
      <label htmlFor={id}>{label}</label>
      {children}
      {hint && <span className="text-[11px] text-ink-3">{hint}</span>}
    </div>
  );
}

const list = (text: string) =>
  text
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

/** The outcome of the last job started from this page for one item. */
function JobLine({ jobId, onDone }: { jobId: string; onDone: () => void }) {
  const job = useJob(jobId);
  const state = job.data?.state;
  const fired = useRef(false);
  useEffect(() => {
    if (!fired.current && state && TERMINAL_JOB_STATES.has(state)) {
      fired.current = true; // once per job: refresh the lists that the job changed
      onDone();
    }
  }, [state, onDone]);
  if (!job.data) return null;
  const j: Job = job.data;
  const result = (j.result ?? {}) as Record<string, unknown>;
  let extra: string | undefined;
  if (j.state === "succeeded" && "unchanged" in result) {
    extra = result.unchanged ? "unchanged, no new version" : `${String(result.rows)} rows (${String(result.rows_read)} read)`;
  }
  return (
    <span className="flex flex-wrap items-center gap-2 text-[12px]" role="status">
      <StateBadge state={j.state} extra={extra} />
      {j.state === "failed" && <span className="text-ink-2">{j.error_message}</span>}
    </span>
  );
}

export default function ConnectionsPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const qc = useQueryClient();
  const project = useProject(projectId);
  const owner = project.data?.role === "owner";
  const editor = owner || project.data?.role === "editor";
  const secrets = useQuery({ queryKey: ["secrets", projectId], queryFn: ({ signal }) => apiGet<SecretOut[]>(`/projects/${projectId}/secrets`, { signal }) });
  const connections = useQuery({ queryKey: ["connections", projectId], queryFn: ({ signal }) => apiGet<ConnectionOut[]>(`/projects/${projectId}/connections`, { signal }) });
  const sources = useQuery({ queryKey: ["dataset-sources", projectId], queryFn: ({ signal }) => apiGet<DatasetSourceOut[]>(`/projects/${projectId}/dataset-sources`, { signal }) });
  const [jobs, setJobs] = useState<Record<string, string>>({});
  const [error, setError] = useState<unknown>(null);
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["secrets", projectId] });
    void qc.invalidateQueries({ queryKey: ["connections", projectId] });
    void qc.invalidateQueries({ queryKey: ["dataset-sources", projectId] });
  };
  const act = async (fn: () => Promise<void>) => {
    setError(null);
    try {
      await fn();
      refresh();
    } catch (e) {
      setError(e);
    }
  };
  const startJob = (key: string, path: string) =>
    act(async () => {
      const job = await apiPost<Job>(path, {});
      setJobs((j) => ({ ...j, [key]: job.id }));
    });

  // New secret
  const [secretName, setSecretName] = useState("");
  const [secretValue, setSecretValue] = useState("");
  const [rotating, setRotating] = useState<string | null>(null);
  // New connection
  const [connName, setConnName] = useState("");
  const [kind, setKind] = useState<Kind>("postgresql");
  const [host, setHost] = useState("");
  const [port, setPort] = useState(DEFAULT_PORT.postgresql);
  const [database, setDatabase] = useState("");
  const [user, setUser] = useState("");
  const [tls, setTls] = useState("verify");
  const [baseUrl, setBaseUrl] = useState("");
  const [authHeader, setAuthHeader] = useState("Authorization");
  const [authScheme, setAuthScheme] = useState("Bearer");
  const [secretId, setSecretId] = useState("");
  // New dataset source
  const [srcConn, setSrcConn] = useState("");
  const [datasetName, setDatasetName] = useState("");
  const [schemaName, setSchemaName] = useState("public");
  const [table, setTable] = useState("");
  const [path, setPath] = useState("");
  const [recordsPath, setRecordsPath] = useState("");
  const [paging, setPaging] = useState("none");
  const [pageParam, setPageParam] = useState("page");
  const [cursorPath, setCursorPath] = useState("");
  const [sinceParam, setSinceParam] = useState("");
  const [mode, setMode] = useState("full");
  const [keys, setKeys] = useState("");
  const [watermark, setWatermark] = useState("");
  const [drift, setDrift] = useState("additive");

  const crumbs = [
    { href: "/projects", label: "Projects" },
    { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" },
  ];
  if (project.isLoading) return <Loading />;
  if (project.error) return <ErrorNotice error={project.error} />;

  const createSecret = () =>
    act(async () => {
      if (rotating) await apiPost(`/secrets/${rotating}/rotate`, { value: secretValue });
      else await apiPost(`/projects/${projectId}/secrets`, { name: secretName, value: secretValue });
      setSecretName("");
      setSecretValue("");
      setRotating(null);
    });
  const createConnection = () =>
    act(async () => {
      const config =
        kind === "rest"
          ? { kind, base_url: baseUrl, auth_header: authHeader, auth_scheme: authScheme }
          : { kind, host, port: Number(port), database, user, tls };
      await apiPost(`/projects/${projectId}/connections`, { name: connName, config, secret_id: secretId || null });
      setConnName("");
    });
  const chosen = connections.data?.find((c) => c.id === srcConn);
  const createSource = () =>
    act(async () => {
      let pagination: Record<string, unknown> = { style: paging };
      if (paging === "page") pagination = { style: "page", page_param: pageParam };
      if (paging === "cursor") pagination = { style: "cursor", cursor_path: cursorPath.split(".").filter(Boolean), cursor_param: pageParam };
      if (paging === "offset") pagination = { style: "offset", offset_param: pageParam, limit_param: "limit" };
      const source =
        chosen?.kind === "rest"
          ? { kind: "rest", path, records_path: recordsPath.split(".").filter(Boolean), pagination, since_param: sinceParam || null }
          : { kind: "table", schema_name: schemaName, table };
      const load = { mode, key_columns: list(keys), watermark_column: watermark || null, drift_policy: drift };
      await apiPost(`/connections/${srcConn}/dataset-sources`, { dataset_name: datasetName, source, load });
      setDatasetName("");
    });

  return (
    <>
      <PageHeader
        title="Connections"
        subtitle="Read-only database and API sources. Each load creates a new dataset version; a load with no changes creates none."
        crumbs={crumbs}
      />
      {error !== null && <ErrorNotice error={error} />}
      <div className="grid gap-4 xl:grid-cols-2">
        <Panel title="Connections">
          {connections.isLoading && <Loading />}
          {connections.error && <ErrorNotice error={connections.error} />}
          {connections.data?.length === 0 && <EmptyState title="No connections yet">{owner ? "Add one below." : "A project owner can add one."}</EmptyState>}
          <ul className="divide-y divide-line">
            {(connections.data ?? []).map((c) => {
              const cfg = c.config as Record<string, unknown>;
              const target = c.kind === "rest" ? String(cfg.base_url) : `${String(cfg.host)}:${String(cfg.port)}/${String(cfg.database)}`;
              const detail = (c.health_detail ?? {}) as Record<string, unknown>;
              return (
                <li key={c.id} className="grid gap-1 py-2">
                  <span className="flex flex-wrap items-center justify-between gap-2">
                    <span className="min-w-0">
                      <span className="block truncate text-[13px] text-ink">{c.name}</span>
                      <span className="block truncate font-mono text-[12px] text-ink-3">
                        {KIND_LABEL[c.kind] ?? c.kind} · {target}
                        {c.secret_name ? ` · secret “${c.secret_name}”` : ""}
                      </span>
                    </span>
                    <span className="flex items-center gap-2">
                      <Tag tone={c.health_status === "ok" ? "accent" : c.health_status === "failed" ? "warn" : "neutral"}>{c.health_status}</Tag>
                      {editor && (
                        <Button onClick={() => void startJob(`check:${c.id}`, `/connections/${c.id}/check`)} aria-label={`Check ${c.name}`}>
                          Check
                        </Button>
                      )}
                    </span>
                  </span>
                  <span className="text-[12px] text-ink-3">
                    {c.health_checked_at ? `Checked ${formatDateTime(c.health_checked_at)}` : "Not checked yet"}
                    {c.health_status === "failed" && typeof detail.message === "string" ? ` — ${detail.message}` : ""}
                  </span>
                  {jobs[`check:${c.id}`] !== undefined && <JobLine jobId={jobs[`check:${c.id}`] ?? ""} onDone={refresh} />}
                </li>
              );
            })}
          </ul>
          {owner && (
            <form
              className="mt-4 grid gap-2 border-t border-line pt-4 sm:grid-cols-2"
              onSubmit={(e) => {
                e.preventDefault();
                void createConnection();
              }}
            >
              <Field id="conn-name" label="Name">
                <input id="conn-name" required value={connName} onChange={(e) => setConnName(e.target.value)} className={cls} />
              </Field>
              <Field id="conn-kind" label="Kind">
                <select
                  id="conn-kind"
                  value={kind}
                  onChange={(e) => {
                    const next = e.target.value as Kind;
                    setKind(next);
                    if (next !== "rest") setPort(DEFAULT_PORT[next]);
                  }}
                  className={cls}
                >
                  <option value="postgresql">PostgreSQL</option>
                  <option value="sqlserver">SQL Server</option>
                  <option value="rest">REST API (JSON, GET only)</option>
                </select>
              </Field>
              {kind === "rest" ? (
                <>
                  <Field id="conn-url" label="Base URL" hint="https only (http only on this computer)">
                    <input id="conn-url" required type="url" value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} className={cls} placeholder="https://api.example.com/v1" />
                  </Field>
                  <Field id="conn-header" label="Auth header" hint="Sent as “scheme secret” (or the secret alone if the scheme is empty)">
                    <span className="flex gap-2">
                      <input id="conn-header" value={authHeader} onChange={(e) => setAuthHeader(e.target.value)} className={cls} aria-label="Header name" />
                      <input value={authScheme} onChange={(e) => setAuthScheme(e.target.value)} className={cls} aria-label="Scheme" />
                    </span>
                  </Field>
                </>
              ) : (
                <>
                  <Field id="conn-host" label="Host">
                    <input id="conn-host" required value={host} onChange={(e) => setHost(e.target.value)} className={cls} />
                  </Field>
                  <Field id="conn-port" label="Port">
                    <input id="conn-port" required inputMode="numeric" value={port} onChange={(e) => setPort(e.target.value)} className={cls} />
                  </Field>
                  <Field id="conn-db" label="Database">
                    <input id="conn-db" required value={database} onChange={(e) => setDatabase(e.target.value)} className={cls} />
                  </Field>
                  <Field id="conn-user" label="User" hint="Use a login that may only read">
                    <input id="conn-user" required value={user} onChange={(e) => setUser(e.target.value)} className={cls} autoComplete="off" />
                  </Field>
                  <Field id="conn-tls" label="TLS">
                    <select id="conn-tls" value={tls} onChange={(e) => setTls(e.target.value)} className={cls}>
                      <option value="verify">Verify certificate and host name</option>
                      <option value="off">Off (only for a database on this computer)</option>
                    </select>
                  </Field>
                </>
              )}
              <Field id="conn-secret" label={kind === "rest" ? "Secret (token)" : "Secret (password)"}>
                <select id="conn-secret" value={secretId} onChange={(e) => setSecretId(e.target.value)} className={cls}>
                  <option value="">None</option>
                  {(secrets.data ?? []).map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name}
                    </option>
                  ))}
                </select>
              </Field>
              <div className="sm:col-span-2">
                <Button type="submit" variant="primary" disabled={!connName}>
                  Add connection
                </Button>
              </div>
            </form>
          )}
        </Panel>

        <Panel title="Secrets">
          <p className="mb-3 text-[12px] text-ink-3">Passwords and tokens are encrypted when stored and are never shown again. Only the runner reads them, for the job that needs them.</p>
          {secrets.isLoading && <Loading />}
          {secrets.error && <ErrorNotice error={secrets.error} />}
          <ul className="divide-y divide-line">
            {(secrets.data ?? []).map((s) => (
              <li key={s.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                <span className="min-w-0">
                  <span className="block truncate text-[13px] text-ink">{s.name}</span>
                  <span className="block truncate text-[12px] text-ink-3">
                    Changed {formatDateTime(s.updated_at)}
                    {s.used_by.length > 0 ? ` · used by ${s.used_by.join(", ")}` : " · not used"}
                  </span>
                </span>
                {owner && (
                  <Button onClick={() => setRotating(s.id)} aria-label={`Replace value of ${s.name}`}>
                    Replace value
                  </Button>
                )}
              </li>
            ))}
          </ul>
          {owner && (
            <form
              className="mt-4 grid gap-2 border-t border-line pt-4 sm:grid-cols-2"
              onSubmit={(e) => {
                e.preventDefault();
                void createSecret();
              }}
            >
              {rotating ? (
                <p className="text-[12px] text-ink-2 sm:col-span-2">
                  New value for “{secrets.data?.find((s) => s.id === rotating)?.name}”.{" "}
                  <button type="button" className="underline" onClick={() => setRotating(null)}>
                    Cancel
                  </button>
                </p>
              ) : (
                <Field id="secret-name" label="Name">
                  <input id="secret-name" required value={secretName} onChange={(e) => setSecretName(e.target.value)} className={cls} autoComplete="off" />
                </Field>
              )}
              <Field id="secret-value" label="Value">
                <input id="secret-value" required type="password" value={secretValue} onChange={(e) => setSecretValue(e.target.value)} className={cls} autoComplete="new-password" />
              </Field>
              <div className="sm:col-span-2">
                <Button type="submit" variant="primary" disabled={!secretValue || (!rotating && !secretName)}>
                  {rotating ? "Replace value" : "Store secret"}
                </Button>
              </div>
            </form>
          )}
        </Panel>
      </div>

      <div className="mt-4">
        <Panel title="Dataset sources">
          {sources.isLoading && <Loading />}
          {sources.error && <ErrorNotice error={sources.error} />}
          {sources.data?.length === 0 && <EmptyState title="No dataset sources yet">A source names a table or an API path to load into a dataset.</EmptyState>}
          <ul className="divide-y divide-line">
            {(sources.data ?? []).map((s) => {
              const src = s.source as Record<string, unknown>;
              const what = src.kind === "table" ? `${String(src.schema_name)}.${String(src.table)}` : String(src.path || "/");
              const load = s.load as Record<string, unknown>;
              const wm = s.watermark as Record<string, unknown> | null;
              return (
                <li key={s.id} className="grid gap-1 py-2">
                  <span className="flex flex-wrap items-center justify-between gap-2">
                    <span className="min-w-0">
                      <span className="block truncate text-[13px] text-ink">
                        {s.dataset_id ? <Link href={`/projects/${projectId}/datasets/${s.dataset_id}`} className="underline">{s.dataset_name}</Link> : s.dataset_name}
                      </span>
                      <span className="block truncate font-mono text-[12px] text-ink-3">
                        {s.connection_name} · {what} · {String(load.mode)}
                        {Array.isArray(load.key_columns) && load.key_columns.length > 0 ? ` · key ${load.key_columns.join(", ")}` : ""}
                      </span>
                    </span>
                    {editor && (
                      <Button variant="primary" onClick={() => void startJob(`load:${s.id}`, `/dataset-sources/${s.id}/runs`)} disabled={Boolean(s.active_job_id)}>
                        {s.active_job_id ? "Loading…" : "Load now"}
                      </Button>
                    )}
                  </span>
                  <span className="text-[12px] text-ink-3">
                    {s.last_load_at ? `Last load ${formatDateTime(s.last_load_at)}` : "Never loaded"}
                    {wm ? ` · watermark ${String(wm.column)} = ${String(wm.value)}` : ""}
                  </span>
                  {jobs[`load:${s.id}`] !== undefined && <JobLine jobId={jobs[`load:${s.id}`] ?? ""} onDone={refresh} />}
                </li>
              );
            })}
          </ul>
          {editor && (connections.data?.length ?? 0) > 0 && (
            <form
              className="mt-4 grid gap-2 border-t border-line pt-4 sm:grid-cols-3"
              onSubmit={(e) => {
                e.preventDefault();
                void createSource();
              }}
            >
              <Field id="src-conn" label="Connection">
                <select id="src-conn" required value={srcConn} onChange={(e) => setSrcConn(e.target.value)} className={cls}>
                  <option value="">Choose…</option>
                  {(connections.data ?? []).map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name} ({KIND_LABEL[c.kind] ?? c.kind})
                    </option>
                  ))}
                </select>
              </Field>
              <Field id="src-name" label="Dataset name">
                <input id="src-name" required value={datasetName} onChange={(e) => setDatasetName(e.target.value)} className={cls} />
              </Field>
              {chosen?.kind === "rest" ? (
                <>
                  <Field id="src-path" label="Path" hint="Added to the base URL, e.g. /orders">
                    <input id="src-path" value={path} onChange={(e) => setPath(e.target.value)} className={cls} />
                  </Field>
                  <Field id="src-records" label="Records path" hint="Dotted path to the list, e.g. data.items (empty: the whole answer)">
                    <input id="src-records" value={recordsPath} onChange={(e) => setRecordsPath(e.target.value)} className={cls} />
                  </Field>
                  <Field id="src-paging" label="Pagination">
                    <select id="src-paging" value={paging} onChange={(e) => setPaging(e.target.value)} className={cls}>
                      <option value="none">None</option>
                      <option value="link">Link header (rel=next)</option>
                      <option value="page">Page number</option>
                      <option value="cursor">Cursor</option>
                      <option value="offset">Offset + limit</option>
                    </select>
                  </Field>
                  {paging !== "none" && paging !== "link" && (
                    <Field id="src-param" label={paging === "offset" ? "Offset parameter" : paging === "cursor" ? "Cursor parameter" : "Page parameter"}>
                      <input id="src-param" value={pageParam} onChange={(e) => setPageParam(e.target.value)} className={cls} />
                    </Field>
                  )}
                  {paging === "cursor" && (
                    <Field id="src-cursor" label="Next cursor path" hint="Dotted path in the answer, e.g. meta.next">
                      <input id="src-cursor" required value={cursorPath} onChange={(e) => setCursorPath(e.target.value)} className={cls} />
                    </Field>
                  )}
                  <Field id="src-since" label="Since parameter" hint="For incremental loads: the API filter that receives the last watermark">
                    <input id="src-since" value={sinceParam} onChange={(e) => setSinceParam(e.target.value)} className={cls} />
                  </Field>
                </>
              ) : (
                <>
                  <Field id="src-schema" label="Schema">
                    <input id="src-schema" required value={schemaName} onChange={(e) => setSchemaName(e.target.value)} className={cls} />
                  </Field>
                  <Field id="src-table" label="Table or view">
                    <input id="src-table" required value={table} onChange={(e) => setTable(e.target.value)} className={cls} />
                  </Field>
                </>
              )}
              <Field id="src-mode" label="Load">
                <select id="src-mode" value={mode} onChange={(e) => setMode(e.target.value)} className={cls}>
                  <option value="full">Full: the version holds exactly what the source returns</option>
                  <option value="incremental">Incremental: read from the watermark on, merge by key</option>
                </select>
              </Field>
              <Field id="src-keys" label="Key columns" hint="Comma-separated; required for incremental loads">
                <input id="src-keys" value={keys} onChange={(e) => setKeys(e.target.value)} className={cls} />
              </Field>
              <Field id="src-wm" label="Watermark column" hint="Increases when a row changes, e.g. updated_at">
                <input id="src-wm" value={watermark} onChange={(e) => setWatermark(e.target.value)} className={cls} />
              </Field>
              <Field id="src-drift" label="When columns change">
                <select id="src-drift" value={drift} onChange={(e) => setDrift(e.target.value)} className={cls}>
                  <option value="additive">Accept new columns; fail on removed or retyped ones</option>
                  <option value="strict">Fail on any change</option>
                </select>
              </Field>
              <p className="text-[12px] text-ink-3 sm:col-span-3">
                Incremental loads do not see rows deleted in the source (no change data capture); run a full load to drop them.
              </p>
              <div className="sm:col-span-3">
                <Button type="submit" variant="primary" disabled={!srcConn || !datasetName}>
                  Add dataset source
                </Button>
              </div>
            </form>
          )}
        </Panel>
      </div>
    </>
  );
}
