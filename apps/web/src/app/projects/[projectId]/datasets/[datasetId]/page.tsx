"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";

import { PreviewTable } from "@/components/preview-table";
import { QualityPanel } from "@/components/quality-panel";
import { ProfileView } from "@/components/profile-view";
import { PageHeader } from "@/components/shell";
import { Button, EmptyState, ErrorNotice, Loading, Notices, Panel, ScrollArea, StateBadge, Tabs, Tag } from "@/components/ui";
import { ApiError, type DatasetVersion, type Job, apiPost, downloadUrl } from "@/lib/api/client";
import { PROFILE_POLLS, keys, useDataset, useJob, useLineage, useProfile, useProject, useRejects, useVersions } from "@/lib/api/hooks";
import { formatBytes, formatCount, formatDateTime, shortDigest } from "@/lib/format";

type TabId = "profile" | "quality" | "preview" | "schema" | "rejects" | "versions" | "lineage";

function Downloads({ v, profile }: { v: DatasetVersion; profile?: { json: string; csv?: string; html?: string } }) {
  const links: [string, string, number][] = [
    ["Normalized snapshot (Parquet)", v.normalized_artifact.id, v.normalized_artifact.byte_size],
    ["Original source file", v.raw_artifact.id, v.raw_artifact.byte_size],
  ];
  if (v.rejects_artifact) links.push(["Rejected-row evidence (JSON)", v.rejects_artifact.id, v.rejects_artifact.byte_size]);
  return (
    <ul className="flex flex-wrap gap-2 text-[12px]" aria-label="Downloads">
      {links.map(([label, id, size]) => (
        <li key={id}>
          <a href={downloadUrl(id)} className="inline-flex h-8 items-center gap-1 rounded-md border border-line-strong bg-surface px-3 text-ink hover:bg-surface-2" download>
            {label} <span className="text-ink-3">· {formatBytes(size)}</span>
          </a>
        </li>
      ))}
      {profile &&
        (
          [
            ["Profile (JSON)", profile.json],
            ["Profile (CSV)", profile.csv],
            ["Profile summary (HTML)", profile.html],
          ] as const
        ).map(([label, id]) =>
          id ? (
            <li key={id}>
              <a href={downloadUrl(id)} className="inline-flex h-8 items-center rounded-md border border-line-strong bg-surface px-3 text-ink hover:bg-surface-2" download>
                {label}
              </a>
            </li>
          ) : null,
        )}
    </ul>
  );
}

function ProfileTab({ v }: { v: DatasetVersion }) {
  const qc = useQueryClient();
  const profile = useProfile(v.id);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<unknown>(null);
  const polled = useJob(job?.id ?? null);
  const running = polled.data && !["succeeded", "failed", "cancelled", "interrupted"].includes(polled.data.state);
  const finishedId = polled.data?.state === "succeeded" ? polled.data.id : null;
  useEffect(() => {
    if (finishedId) void qc.invalidateQueries({ queryKey: keys.profile(v.id) });
  }, [finishedId, qc, v.id]);
  const [mode, setMode] = useState<"exact" | "sample">("exact");
  const [sampleSize, setSampleSize] = useState(100_000);
  const [seed, setSeed] = useState(42);
  const rerun = async () => {
    setError(null);
    try {
      const body = mode === "exact" ? { mode } : { mode, sample_size: sampleSize, seed };
      setJob(await apiPost<Job>(`/dataset-versions/${v.id}/profile-runs`, body));
    } catch (e) {
      setError(e);
    }
  };
  const notFound = profile.error instanceof ApiError && profile.error.code === "profile_not_found";
  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2">
        <label className="text-[12px] text-ink-2">
          Mode
          <select aria-label="Profile mode" value={mode} onChange={(e) => setMode(e.target.value as "exact" | "sample")} className="ml-1 h-8 rounded-md border border-line-strong bg-surface px-2 text-ink">
            <option value="exact">Exact (all rows)</option>
            <option value="sample">Seeded sample</option>
          </select>
        </label>
        {mode === "sample" && (
          <>
            <label className="text-[12px] text-ink-2">
              Sample rows
              <input type="number" min={1000} max={10000000} value={sampleSize} onChange={(e) => setSampleSize(Number(e.target.value))} className="ml-1 h-8 w-28 rounded-md border border-line-strong bg-surface px-2 text-ink" />
            </label>
            <label className="text-[12px] text-ink-2">
              Seed
              <input type="number" min={0} value={seed} onChange={(e) => setSeed(Number(e.target.value))} className="ml-1 h-8 w-20 rounded-md border border-line-strong bg-surface px-2 text-ink" />
            </label>
          </>
        )}
        <Button onClick={() => void rerun()} disabled={Boolean(running)}>
          Re-run profile
        </Button>
        {polled.data && <StateBadge state={polled.data.state} />}
        {polled.data?.state === "failed" && <span className="text-[12px] text-danger">{polled.data.error_message}</span>}
      </div>
      {error !== null && <ErrorNotice error={error} />}
      {profile.isPending && <Loading label="Loading profile…" />}
      {notFound && profile.errorUpdateCount < PROFILE_POLLS && (
        <div role="status">
          <Loading label="Waiting for the profile job (it runs automatically after import)…" />
        </div>
      )}
      {notFound && profile.errorUpdateCount >= PROFILE_POLLS && (
        <EmptyState title="No profile yet">
          No profile has been computed for this version. Check “Recent runs” on the project page, or re-run it here.
        </EmptyState>
      )}
      {profile.error && !notFound && <ErrorNotice error={profile.error} onRetry={() => profile.refetch()} />}
      {profile.data && (
        <>
          <Downloads
            v={v}
            profile={{ json: profile.data.artifact.id, csv: profile.data.csv_artifact?.id, html: profile.data.html_artifact?.id }}
          />
          <ProfileView report={profile.data} />
        </>
      )}
      {!profile.data && !profile.isPending && <Downloads v={v} />}
    </div>
  );
}

function SchemaTab({ v }: { v: DatasetVersion }) {
  return (
    <Panel title="Schema" bodyClassName="overflow-x-auto">
      <table className="data-table" aria-label="Schema">
        <thead>
          <tr>
            <th scope="col">#</th>
            <th scope="col">Name</th>
            <th scope="col">Logical type</th>
            <th scope="col">Unit</th>
            <th scope="col">Source column</th>
          </tr>
        </thead>
        <tbody>
          {v.dataset_schema.columns.map((c, i) => (
            <tr key={c.name}>
              <td className="num text-ink-3">{i + 1}</td>
              <td className="font-semibold">{c.name}</td>
              <td className="font-mono text-[12px]">
                {c.logical_type}
                {c.logical_type === "decimal" ? `(${c.precision},${c.scale})` : ""}
              </td>
              <td>{c.unit ?? <span className="text-ink-3">—</span>}</td>
              <td className="num text-ink-3">{c.source_index != null ? `#${c.source_index + 1}` : "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <details className="border-t border-line p-3 text-[12px]">
        <summary className="cursor-pointer text-ink-2">Import options (as recorded)</summary>
        <ScrollArea as="pre" label="Import options" className="mt-2 overflow-auto font-mono text-[11px] text-ink-2">{JSON.stringify(v.import_options, null, 2)}</ScrollArea>
      </details>
    </Panel>
  );
}

function RejectsTab({ v }: { v: DatasetVersion }) {
  const rejects = useRejects(v.id, true);
  if (v.rejected_line_count === 0) return <EmptyState title="No rejected lines">Every source line was parsed and cast successfully.</EmptyState>;
  if (rejects.isPending) return <Loading />;
  if (rejects.error) return <ErrorNotice error={rejects.error} />;
  const data = rejects.data;
  if (!data) return null;
  return (
    <Panel title={`Rejected source lines (${formatCount(data.rejected_line_count)})`} bodyClassName="max-h-[560px] overflow-auto">
      <p className="px-4 py-2 text-[12px] text-ink-3">
        Line numbering: {data.line_numbering}. {data.evidence_truncated ? "Evidence is capped; not all lines are listed." : ""}
      </p>
      <table className="data-table text-[12px]" aria-label="Rejected lines">
        <thead>
          <tr>
            <th scope="col" className="r">
              Line
            </th>
            <th scope="col">Column</th>
            <th scope="col">Error</th>
            <th scope="col">Message</th>
            <th scope="col">Raw line</th>
          </tr>
        </thead>
        <tbody>
          {data.rows.map((r, i) => (
            <tr key={i}>
              <td className="num r">{String(r.line ?? "—")}</td>
              <td>{String(r.column ?? "—")}</td>
              <td className="font-mono text-[11px]">{String(r.error_type)}</td>
              <td className="max-w-sm text-ink-2">{String(r.message)}</td>
              <td className="max-w-sm truncate font-mono text-[11px]" title={String(r.raw_line ?? "")}>
                {String(r.raw_line ?? "")}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </Panel>
  );
}

function LineageTab({ v }: { v: DatasetVersion }) {
  const lineage = useLineage(v.id, true);
  if (lineage.isPending) return <Loading />;
  if (lineage.error) return <ErrorNotice error={lineage.error} />;
  const data = lineage.data;
  if (!data || data.links.length === 0)
    return <EmptyState title="Nothing derived yet">Workflow outputs computed from this version will appear here, with the node and run that produced them.</EmptyState>;
  const labels = new Map(data.nodes.map((n) => [n.artifact_id, n]));
  return (
    <Panel title={`Downstream lineage (${data.links.length} step${data.links.length === 1 ? "" : "s"})`} bodyClassName="max-h-[560px] overflow-auto">
      <table className="data-table text-[12px]" aria-label="Lineage">
        <thead>
          <tr>
            <th scope="col">From artifact</th>
            <th scope="col">Node</th>
            <th scope="col">To artifact</th>
            <th scope="col">Run</th>
          </tr>
        </thead>
        <tbody>
          {data.links.map((l, i) => (
            <tr key={i}>
              <td className="font-mono text-[11px]">{labels.get(l.input_artifact_id)?.label ?? l.input_artifact_id.slice(0, 8)} · {shortDigest(labels.get(l.input_artifact_id)?.digest ?? "")}</td>
              <td>
                <span className="font-mono">{l.node_id}</span> <span className="text-ink-3">({l.node_type})</span>
              </td>
              <td className="font-mono text-[11px]">
                <a className="text-accent hover:underline" href={downloadUrl(l.output_artifact_id)} download>
                  {labels.get(l.output_artifact_id)?.kind ?? "artifact"} · {shortDigest(labels.get(l.output_artifact_id)?.digest ?? "")}
                </a>
              </td>
              <td className="font-mono text-[11px] text-ink-3">{l.run_id.slice(0, 8)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {data.truncated && <p className="p-2 text-[11px] text-ink-3">Showing the first 500 steps.</p>}
    </Panel>
  );
}

function VersionsTab({ datasetId, current, onSelect }: { datasetId: string; current: string; onSelect: (id: string) => void }) {
  const versions = useVersions(datasetId);
  if (versions.isPending) return <Loading />;
  if (versions.error) return <ErrorNotice error={versions.error} />;
  return (
    <Panel title="Immutable version history" bodyClassName="overflow-x-auto">
      <table className="data-table" aria-label="Versions">
        <thead>
          <tr>
            <th scope="col">Version</th>
            <th scope="col" className="r">
              Rows
            </th>
            <th scope="col" className="r">
              Rejected
            </th>
            <th scope="col">Digest</th>
            <th scope="col">Source</th>
            <th scope="col">Created</th>
          </tr>
        </thead>
        <tbody>
          {versions.data?.map((v) => (
            <tr key={v.id}>
              <td>
                <button type="button" className="font-semibold text-accent hover:underline" aria-pressed={v.id === current} onClick={() => onSelect(v.id)}>
                  v{v.version_number}
                </button>
                {v.id === current && <span className="ml-1 text-[11px] text-ink-3">(viewing)</span>}
              </td>
              <td className="num r">{formatCount(v.row_count)}</td>
              <td className="num r">{formatCount(v.rejected_line_count)}</td>
              <td className="font-mono text-[11px]">{shortDigest(v.digest)}</td>
              <td className="text-ink-2">{v.source_display_name}</td>
              <td className="num text-ink-3">{formatDateTime(v.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Panel>
  );
}

export default function DatasetPage() {
  const { projectId, datasetId } = useParams<{ projectId: string; datasetId: string }>();
  const project = useProject(projectId);
  const dataset = useDataset(datasetId);
  const versions = useVersions(datasetId);
  const [tab, setTab] = useState<TabId>("profile");
  const [versionId, setVersionId] = useState<string | null>(null);

  if (dataset.error) return <ErrorNotice error={dataset.error} onRetry={() => dataset.refetch()} />;
  if (dataset.isPending) return <Loading />;
  const d = dataset.data;
  const v = (versionId ? versions.data?.find((x) => x.id === versionId) : null) ?? d.latest_version;

  return (
    <>
      <PageHeader
        crumbs={[
          { href: "/projects", label: "Projects" },
          { href: `/projects/${projectId}`, label: project.data?.name ?? "Project" },
        ]}
        title={d.name}
        subtitle={
          v ? (
            <span className="flex flex-wrap items-center gap-2">
              <Tag tone="accent">v{v.version_number}</Tag>
              <span className="num">{formatCount(v.row_count)} rows</span>·<span>{v.dataset_schema.columns.length} columns</span>·
              <span className="font-mono text-[11px]">{shortDigest(v.digest)}</span>·<span>from {v.source_display_name}</span>
            </span>
          ) : (
            "No versions"
          )
        }
      />
      {!v ? (
        <EmptyState title="This dataset has no versions." />
      ) : (
        <div className="space-y-4">
          <Notices items={v.warnings} />
          <Tabs<TabId>
            label="Dataset views"
            active={tab}
            onChange={setTab}
            tabs={[
              { id: "profile", label: "Profile" },
              { id: "quality", label: "Quality" },
              { id: "preview", label: "Preview" },
              { id: "schema", label: "Schema" },
              { id: "rejects", label: `Rejected records (${formatCount(v.rejected_line_count)})` },
              { id: "versions", label: `Versions (${d.version_count})` },
              { id: "lineage", label: "Lineage" },
            ]}
          />
          <div role="tabpanel">
            {tab === "profile" && <ProfileTab key={v.id} v={v} />}
            {tab === "quality" && <QualityPanel key={v.id} v={v} />}
            {tab === "preview" && <PreviewTable key={v.id} versionId={v.id} />}
            {tab === "schema" && <SchemaTab v={v} />}
            {tab === "rejects" && <RejectsTab v={v} />}
            {tab === "lineage" && <LineageTab v={v} />}
            {tab === "versions" && <VersionsTab datasetId={datasetId} current={v.id} onSelect={setVersionId} />}
          </div>
        </div>
      )}
    </>
  );
}
