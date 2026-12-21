"use client";

import "@xyflow/react/style.css";

import { useQueryClient } from "@tanstack/react-query";
import {
  Background,
  Controls,
  type Connection,
  type Edge,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  addEdge,
  useEdgesState,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import { type DragEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { PreviewTable } from "@/components/preview-table";
import { ExportBundleButton } from "@/components/workflow/export-button";
import { Button, ErrorNotice, ScrollArea, StateBadge, Tabs, Tag } from "@/components/ui";
import {
  type Job,
  type NodeRunOut,
  type NodeTypeInfo,
  type RevisionOut,
  type SqlExportOut,
  type ValidationReport,
  type WorkflowDocument,
  type WorkflowOut,
  TERMINAL_JOB_STATES,
  apiGet,
  apiPost,
  downloadUrl,
} from "@/lib/api/client";
import { useDatasets, useJob, useNodeTypes, useRunNodes, useVersions } from "@/lib/api/hooks";
import { formatCount } from "@/lib/format";

import { type AxiomNode, NodeCard } from "./node-card";
import { type ColumnContext, type JsonSchema, SchemaForm } from "./schema-form";

const nodeTypesMap = { axiom: NodeCard };
type SaveState = "saved" | "dirty" | "saving" | "error";

const inspectorSelect = "mt-0.5 h-8 w-full rounded border border-line-strong bg-surface px-2 text-[12px] text-ink";

function key(t: string, v: number) {
  return `${t}@${v}`;
}

function toFlow(doc: WorkflowDocument, infos: Map<string, NodeTypeInfo>): { nodes: AxiomNode[]; edges: Edge[] } {
  const nodes: AxiomNode[] = (doc.graph.nodes ?? []).map((spec, i) => ({
    id: spec.id,
    type: "axiom",
    position: doc.layout?.[spec.id] ?? { x: 60 + (i % 4) * 260, y: 60 + Math.floor(i / 4) * 180 },
    data: { spec, info: infos.get(key(spec.type, spec.version)) },
  }));
  const edges: Edge[] = (doc.graph.edges ?? []).map((e) => ({
    id: `${e.from_node}.${e.from_port}->${e.to_node}.${e.to_port}`,
    source: e.from_node,
    sourceHandle: e.from_port,
    target: e.to_node,
    targetHandle: e.to_port,
  }));
  return { nodes, edges };
}

function toDocument(nodes: AxiomNode[], edges: Edge[]): WorkflowDocument {
  return {
    graph: {
      schema_version: 1,
      nodes: nodes.map((n) => n.data.spec),
      edges: edges.map((e) => ({
        from_node: e.source,
        from_port: e.sourceHandle ?? "table",
        to_node: e.target,
        to_port: e.targetHandle ?? "table",
      })),
    },
    layout: Object.fromEntries(nodes.map((n) => [n.id, { x: Math.round(n.position.x), y: Math.round(n.position.y) }])),
  };
}

function SourceConfig({
  projectId,
  config,
  onChange,
}: {
  projectId: string;
  config: Record<string, unknown>;
  onChange: (c: Record<string, unknown>) => void;
}) {
  const datasets = useDatasets(projectId);
  const datasetId = (config.dataset_id as string | undefined) ?? "";
  const versions = useVersions(datasetId || "none");
  const policy = (config.version_policy as string | undefined) ?? "pinned";
  return (
    <div className="space-y-2 text-[12px]">
      <label className="block font-semibold text-ink-2">
        Dataset
        <select
          aria-label="Source dataset"
          className="mt-0.5 block h-7 w-full rounded border border-line-strong bg-surface px-1.5 font-normal text-ink"
          value={datasetId}
          onChange={(e) => {
            const ds = datasets.data?.items.find((d) => d.id === e.target.value);
            onChange({ dataset_id: e.target.value || null, version_policy: policy, dataset_version_id: policy === "pinned" ? (ds?.latest_version?.id ?? null) : null });
          }}
        >
          <option value="">Choose dataset…</option>
          {datasets.data?.items.map((d) => (
            <option key={d.id} value={d.id}>
              {d.name}
            </option>
          ))}
        </select>
      </label>
      <fieldset>
        <legend className="font-semibold text-ink-2">Version</legend>
        <label className="mr-3 inline-flex items-center gap-1">
          <input type="radio" checked={policy === "pinned"} onChange={() => onChange({ ...config, version_policy: "pinned", dataset_version_id: versions.data?.[0]?.id ?? null })} />
          Pinned version
        </label>
        <label className="inline-flex items-center gap-1">
          <input type="radio" checked={policy === "latest"} onChange={() => onChange({ ...config, version_policy: "latest", dataset_version_id: null })} />
          Latest at run time
        </label>
      </fieldset>
      {policy === "pinned" && datasetId && (
        <select
          aria-label="Dataset version"
          className="block h-7 w-full rounded border border-line-strong bg-surface px-1.5 text-ink"
          value={(config.dataset_version_id as string | undefined) ?? ""}
          onChange={(e) => onChange({ ...config, dataset_version_id: e.target.value })}
        >
          {versions.data?.map((v) => (
            <option key={v.id} value={v.id}>
              v{v.version_number} · {formatCount(v.row_count)} rows
            </option>
          ))}
        </select>
      )}
      <p className="text-[11px] text-ink-3">“Latest” is resolved to an exact version once, when a run starts, and recorded in the run.</p>
    </div>
  );
}

function Editor({ workflow, projectId }: { workflow: WorkflowOut; projectId: string }) {
  const qc = useQueryClient();
  const registry = useNodeTypes();
  const infos = useMemo(() => new Map((registry.data ?? []).map((t) => [key(t.type, t.version), t])), [registry.data]);
  const initial = useMemo(() => toFlow(workflow.draft, infos), [workflow.draft, infos]);
  const [nodes, setNodes, onNodesChange] = useNodesState<AxiomNode>(initial.nodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>(initial.edges);
  const { screenToFlowPosition } = useReactFlow();
  const [selected, setSelected] = useState<string | null>(null);
  const [report, setReport] = useState<ValidationReport | null>(null);
  const [saveState, setSaveState] = useState<SaveState>("saved");
  const [revision, setRevision] = useState<RevisionOut | null>(workflow.latest_revision ?? null);
  const [job, setJob] = useState<Job | null>(null);
  const [useCache, setUseCache] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [panel, setPanel] = useState<"problems" | "run" | "output">("problems");
  const [sqlExport, setSqlExport] = useState<SqlExportOut | null>(null);
  const loaded = useRef(false);

  // Rebind registry info once node types load.
  useEffect(() => {
    if (!registry.data) return;
    setNodes((ns) => ns.map((n) => ({ ...n, data: { ...n.data, info: infos.get(key(n.data.spec.type, n.data.spec.version)) } })));
  }, [registry.data, infos, setNodes]);

  const doc = useMemo(() => toDocument(nodes, edges), [nodes, edges]);
  const docJson = JSON.stringify(doc);

  const validate = useCallback(async (d: WorkflowDocument) => {
    try {
      setReport(await apiPost<ValidationReport>(`/projects/${projectId}/workflow-validations`, { document: d }));
    } catch (e) {
      setError(e);
    }
  }, [projectId]);

  // Autosave the draft (debounced), then validate it.
  useEffect(() => {
    if (!loaded.current) {
      loaded.current = true;
      void validate(JSON.parse(docJson) as WorkflowDocument);
      return;
    }
    setSaveState("dirty");
    const t = setTimeout(async () => {
      setSaveState("saving");
      try {
        const d = JSON.parse(docJson) as WorkflowDocument;
        await apiPost(`/workflows/${workflow.id}/draft`, { document: d });
        setSaveState("saved");
        await validate(d);
      } catch (e) {
        setSaveState("error");
        setError(e);
      }
    }, 1200);
    return () => clearTimeout(t);
  }, [docJson, workflow.id, validate]);

  const polled = useJob(job?.id ?? null);
  const currentJob = polled.data ?? job;
  const active = Boolean(currentJob && !TERMINAL_JOB_STATES.has(currentJob.state));
  const runNodes = useRunNodes(currentJob?.run_id ?? null, active);
  const finished = currentJob && !active ? currentJob.id : null;
  useEffect(() => {
    if (finished) void runNodes.refetch();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [finished]);
  const runByNode = useMemo(() => new Map((runNodes.data ?? []).map((n) => [n.node_id, n])), [runNodes.data]);

  const issuesByNode = useMemo(() => {
    const m = new Map<string, number>();
    for (const e of report?.errors ?? []) if (e.node_id) m.set(e.node_id, (m.get(e.node_id) ?? 0) + 1);
    return m;
  }, [report]);

  const displayNodes = useMemo(
    () =>
      nodes.map((n) => {
        const r = runByNode.get(n.id);
        return { ...n, data: { ...n.data, issues: issuesByNode.get(n.id) ?? 0, status: r?.status, rowsOut: r?.rows_out ?? null, cacheHit: r?.cache_hit } };
      }),
    [nodes, runByNode, issuesByNode],
  );

  const isValidConnection = useCallback(
    (c: Connection | Edge) => {
      if (c.source === c.target) return false;
      const src = nodes.find((n) => n.id === c.source)?.data.info;
      const dst = nodes.find((n) => n.id === c.target)?.data.info;
      const out = src?.outputs.find((p) => p.name === c.sourceHandle);
      const inp = dst?.inputs.find((p) => p.name === c.targetHandle);
      if (!out || !inp || out.port_type !== inp.port_type) return false;
      return !edges.some((e) => e.target === c.target && e.targetHandle === c.targetHandle);
    },
    [nodes, edges],
  );

  const onConnect = useCallback(
    (c: Connection) =>
      setEdges((eds) => addEdge({ ...c, id: `${c.source}.${c.sourceHandle}->${c.target}.${c.targetHandle}` }, eds)),
    [setEdges],
  );

  /** Connect one input to `node.port`, replacing its current connection; "" disconnects it. */
  const connectInput = (target: string, targetHandle: string, from: string) =>
    setEdges((eds) => {
      const rest = eds.filter((e) => !(e.target === target && e.targetHandle === targetHandle));
      const dot = from.lastIndexOf(".");
      if (dot < 0) return rest;
      const [source, sourceHandle] = [from.slice(0, dot), from.slice(dot + 1)];
      return addEdge({ source, sourceHandle, target, targetHandle, id: `${source}.${sourceHandle}->${target}.${targetHandle}` }, rest);
    });

  const addNode = useCallback(
    (info: NodeTypeInfo, position?: { x: number; y: number }) => {
      const base = info.type.split(".").pop() ?? "node";
      let n = 1;
      const ids = new Set(nodes.map((x) => x.id));
      while (ids.has(`${base}_${n}`)) n++;
      const id = `${base}_${n}`;
      setNodes((ns) => [
        ...ns,
        {
          id,
          type: "axiom",
          position: position ?? { x: 80 + (ns.length % 4) * 240, y: 80 + Math.floor(ns.length / 4) * 170 },
          data: { spec: { id, type: info.type, version: info.version, config: {} }, info },
        },
      ]);
      setSelected(id);
    },
    [nodes, setNodes],
  );

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    const k = e.dataTransfer.getData("application/x-axiom-node");
    const info = infos.get(k);
    if (info) addNode(info, screenToFlowPosition({ x: e.clientX, y: e.clientY }));
  };

  const updateConfig = (id: string, config: Record<string, unknown>) =>
    setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, spec: { ...n.data.spec, config: config as never } } } : n)));

  const saveRevision = async (): Promise<RevisionOut | null> => {
    setError(null);
    try {
      const rev = await apiPost<RevisionOut>(`/workflows/${workflow.id}/revisions`, { document: doc });
      setRevision(rev);
      void qc.invalidateQueries({ queryKey: ["revisions", workflow.id] });
      return rev;
    } catch (e) {
      setError(e);
      setPanel("problems");
      return null;
    }
  };

  const run = async () => {
    const rev = await saveRevision();
    if (!rev) return;
    try {
      setJob(await apiPost<Job>(`/workflow-revisions/${rev.id}/runs`, { use_cache: useCache }));
      setPanel("run");
    } catch (e) {
      setError(e);
    }
  };

  const exportSql = async () => {
    if (!revision || !selected) return;
    try {
      setSqlExport(await apiGet<SqlExportOut>(`/workflow-revisions/${revision.id}/sql?target=${encodeURIComponent(selected)}`));
    } catch (e) {
      setError(e);
    }
  };

  const sel = nodes.find((n) => n.id === selected);
  const selRun: NodeRunOut | undefined = selected ? runByNode.get(selected) : undefined;
  const ctx: ColumnContext = useMemo(() => {
    const out: ColumnContext = {};
    if (!sel) return out;
    for (const e of edges.filter((x) => x.target === sel.id)) {
      const cols = report?.schemas?.[e.source]?.[e.sourceHandle ?? "table"]?.columns.map((c) => c.name);
      if (cols) out[e.targetHandle ?? "table"] = cols;
    }
    return out;
  }, [sel, edges, report]);

  const categories = useMemo(() => {
    const m = new Map<string, NodeTypeInfo[]>();
    for (const t of registry.data ?? []) m.set(t.category, [...(m.get(t.category) ?? []), t]);
    return [...m.entries()];
  }, [registry.data]);

  const saveLabel = { saved: "Draft saved", dirty: "Unsaved changes", saving: "Saving…", error: "Save failed" }[saveState];
  const errors = report?.errors ?? [];
  const warnings = report?.warnings ?? [];

  return (
    <div className="flex h-[calc(100vh-150px)] min-h-[560px] flex-col rounded-lg border border-line bg-surface">
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
        <span className="text-[12px] text-ink-3" aria-live="polite">{saveLabel}</span>
        {report && (report.valid ? <Tag tone="accent">valid</Tag> : <Tag tone="warn">{errors.length} problem{errors.length === 1 ? "" : "s"}</Tag>)}
        {revision && <Tag>revision v{revision.version_number}</Tag>}
        <span className="ml-auto flex items-center gap-2">
          <label className="flex items-center gap-1 text-[12px] text-ink-2">
            <input type="checkbox" checked={useCache} onChange={(e) => setUseCache(e.target.checked)} />
            Use cache
          </label>
          <ExportBundleButton revisionId={revision?.id ?? null} />
          <Button onClick={() => void validate(doc)}>Validate</Button>
          <Button onClick={() => void saveRevision()} disabled={!report?.valid}>
            Save revision
          </Button>
          <Button variant="primary" onClick={() => void run()} disabled={!report?.valid || active}>
            {active ? "Running…" : "Run"}
          </Button>
        </span>
      </div>
      {error !== null && (
        <div className="border-b border-line p-2">
          <ErrorNotice error={error} />
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        <aside className="w-48 shrink-0 overflow-auto border-r border-line p-2" aria-label="Node palette">
          {categories.map(([cat, list]) => (
            <div key={cat} className="mb-3">
              <p className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-ink-3">{cat}</p>
              {list.map((t) => (
                <button
                  key={key(t.type, t.version)}
                  type="button"
                  draggable
                  onDragStart={(e) => e.dataTransfer.setData("application/x-axiom-node", key(t.type, t.version))}
                  onClick={() => addNode(t)}
                  title={t.description}
                  className="mb-1 block w-full rounded border border-line px-2 py-1 text-left text-[12px] hover:border-accent hover:bg-accent-soft"
                >
                  {t.title}
                </button>
              ))}
            </div>
          ))}
        </aside>
        <div className="min-w-0 flex-1" onDragOver={(e) => e.preventDefault()} onDrop={onDrop}>
          <ReactFlow
            nodes={displayNodes}
            edges={edges}
            nodeTypes={nodeTypesMap}
            onNodesChange={onNodesChange}
            onEdgesChange={onEdgesChange}
            onConnect={onConnect}
            isValidConnection={isValidConnection}
            onNodeClick={(_, n) => setSelected(n.id)}
            onPaneClick={() => setSelected(null)}
            fitView
            proOptions={{ hideAttribution: false }}
          >
            <Background gap={16} />
            <Controls />
            <MiniMap pannable zoomable />
          </ReactFlow>
        </div>
        <aside className="w-80 shrink-0 overflow-auto border-l border-line p-3" aria-label="Inspector">
          {nodes.length > 0 && (
            <label className="mb-3 block text-[12px] text-ink-2">
              Step to configure
              <select className={inspectorSelect} value={selected ?? ""} onChange={(e) => setSelected(e.target.value || null)}>
                <option value="">None selected</option>
                {nodes.map((n) => (
                  <option key={n.id} value={n.id}>
                    {n.id} · {n.data.info?.title ?? n.data.spec.type}
                  </option>
                ))}
              </select>
            </label>
          )}
          {!sel && <p className="text-[12px] text-ink-3">Select a node to configure it, or add one from the palette. Connect nodes by dragging from an output handle to a matching input, or choose the input here.</p>}
          {sel && (
            <div className="space-y-3">
              <div>
                <p className="text-[13px] font-semibold">{sel.data.info?.title ?? sel.data.spec.type}</p>
                <p className="font-mono text-[11px] text-ink-3">
                  {sel.id} · {sel.data.spec.type} v{sel.data.spec.version}
                </p>
                <p className="mt-1 text-[11px] leading-snug text-ink-3">{sel.data.info?.description}</p>
              </div>
              {errors.filter((e) => e.node_id === sel.id).map((e, i) => (
                <p key={i} role="alert" className="rounded border border-danger/40 bg-danger-soft px-2 py-1 text-[12px] text-danger">
                  {e.message} <span className="font-mono text-[10px] text-ink-3">{e.code}</span>
                </p>
              ))}
              {/* The same connections as on the canvas, without dragging. */}
              {sel.data.info?.inputs.map((port) => (
                <label key={port.name} className="block text-[12px] text-ink-2">
                  Input “{port.name}” from
                  <select
                    className={inspectorSelect}
                    value={edges.filter((e) => e.target === sel.id && e.targetHandle === port.name).map((e) => `${e.source}.${e.sourceHandle}`)[0] ?? ""}
                    onChange={(e) => connectInput(sel.id, port.name, e.target.value)}
                  >
                    <option value="">Not connected</option>
                    {nodes
                      .filter((n) => n.id !== sel.id)
                      .flatMap((n) => (n.data.info?.outputs ?? []).filter((o) => o.port_type === port.port_type).map((o) => `${n.id}.${o.name}`))
                      .map((v) => (
                        <option key={v}>{v}</option>
                      ))}
                  </select>
                </label>
              ))}
              {sel.data.spec.type === "dataset.source" ? (
                <SourceConfig projectId={projectId} config={sel.data.spec.config as Record<string, unknown>} onChange={(c) => updateConfig(sel.id, c)} />
              ) : sel.data.info ? (
                <SchemaForm
                  key={sel.id}
                  formId={sel.id}
                  schema={sel.data.info.config_schema as JsonSchema}
                  value={sel.data.spec.config as Record<string, unknown>}
                  onChange={(c) => updateConfig(sel.id, c)}
                  ctx={ctx}
                />
              ) : null}
              <div className="flex flex-wrap gap-2 border-t border-line pt-2">
                <Button variant="danger" onClick={() => { setNodes((ns) => ns.filter((n) => n.id !== sel.id)); setEdges((es) => es.filter((e) => e.source !== sel.id && e.target !== sel.id)); setSelected(null); }}>
                  Delete node
                </Button>
                <Button onClick={() => void exportSql()} disabled={!revision} title={revision ? "SQL for this node's output (saved revision)" : "Save a revision first"}>
                  Export SQL
                </Button>
              </div>
              {sqlExport && sqlExport.target === sel.id && (
                <div className="space-y-1 text-[12px]">
                  {sqlExport.supported ? (
                    <>
                      <ScrollArea as="pre" label="Generated SQL" className="max-h-64 overflow-auto rounded border border-line bg-surface-2 p-2 font-mono text-[11px]">{sqlExport.sql}</ScrollArea>
                      <ul className="list-disc pl-4 text-[11px] text-ink-3">
                        {sqlExport.limitations.map((l) => (
                          <li key={l}>{l}</li>
                        ))}
                      </ul>
                    </>
                  ) : (
                    <div role="alert" className="rounded border border-warn/40 bg-warn-soft p-2">
                      <p className="font-semibold text-warn">Not exportable to SQL</p>
                      <ul className="list-disc pl-4">
                        {sqlExport.blockers.map((b) => (
                          <li key={b}>{b}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </aside>
      </div>
      <div className="h-64 shrink-0 overflow-auto border-t border-line">
        <div className="px-3 pt-1">
          <Tabs<"problems" | "run" | "output">
            label="Workflow panels"
            active={panel}
            onChange={setPanel}
            tabs={[
              { id: "problems", label: `Problems (${errors.length})` },
              { id: "run", label: currentJob ? `Run · ${currentJob.state}` : "Run" },
              { id: "output", label: selected ? `Output · ${selected}` : "Output" },
            ]}
          />
        </div>
        <div role="tabpanel" className="p-3 text-[12px]">
          {panel === "problems" &&
            (errors.length + warnings.length === 0 ? (
              <p className="text-ink-3">{report ? "No problems found." : "Validation runs after each autosave."}</p>
            ) : (
              <ul className="space-y-1">
                {errors.map((e, i) => (
                  <li key={`e${i}`}>
                    <button type="button" className="text-left hover:underline" onClick={() => e.node_id && setSelected(e.node_id)}>
                      <span className="font-semibold text-danger">Error</span> {e.node_id && <span className="font-mono">{e.node_id}</span>}: {e.message}
                    </button>
                  </li>
                ))}
                {warnings.map((w, i) => (
                  <li key={`w${i}`}>
                    <span className="font-semibold text-warn">Warning</span> {w.node_id && <span className="font-mono">{w.node_id}</span>}: {w.message}
                  </li>
                ))}
              </ul>
            ))}
          {panel === "run" &&
            (!currentJob ? (
              <p className="text-ink-3">No run yet. Runs execute an immutable saved revision.</p>
            ) : (
              <div className="space-y-2">
                <div className="flex items-center gap-2">
                  <StateBadge state={currentJob.state} />
                  <span className="font-mono text-[11px] text-ink-3">run {currentJob.run_id}</span>
                  {currentJob.error_message && <span className="text-danger">{currentJob.error_message}</span>}
                  {active && (
                    <Button variant="ghost" onClick={() => void apiPost(`/jobs/${currentJob.id}/cancel`, {})}>
                      Cancel
                    </Button>
                  )}
                </div>
                <table className="data-table" aria-label="Node runs">
                  <thead>
                    <tr>
                      <th scope="col">Node</th>
                      <th scope="col">Status</th>
                      <th scope="col" className="r">Rows out</th>
                      <th scope="col" className="r">ms</th>
                      <th scope="col">Detail</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(runNodes.data ?? []).map((n) => (
                      <tr key={n.id}>
                        <td>
                          <button type="button" className="font-mono text-accent hover:underline" onClick={() => { setSelected(n.node_id); setPanel("output"); }}>
                            {n.node_id}
                          </button>
                        </td>
                        <td>
                          <StateBadge state={n.status} extra={n.cache_hit ? "cached" : undefined} />
                        </td>
                        <td className="num r">{n.rows_out == null ? "—" : formatCount(n.rows_out)}</td>
                        <td className="num r">{n.duration_ms ?? "—"}</td>
                        <td className="max-w-md truncate" title={n.error_message ?? undefined}>
                          {n.error_message ?? (n.warnings ?? []).map((w) => w.message).join(" · ")}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ))}
          {panel === "output" &&
            (!selRun ? (
              <p className="text-ink-3">Select a node that has run to see its outputs and diagnostics.</p>
            ) : (
              <div className="space-y-2">
                <div className="flex flex-wrap gap-2">
                  {selRun.outputs.map((o) => (
                    <a key={o.artifact_id} href={downloadUrl(o.artifact_id)} download className="rounded border border-line-strong px-2 py-1 hover:bg-surface-2">
                      Download {o.port} ({o.port_type})
                    </a>
                  ))}
                </div>
                {Object.keys(selRun.diagnostics).length > 0 && (
                  <details>
                    <summary className="cursor-pointer text-ink-2">Diagnostics</summary>
                    <ScrollArea as="pre" label="Diagnostics" className="mt-1 max-h-40 overflow-auto font-mono text-[11px]">{JSON.stringify(selRun.diagnostics, null, 2)}</ScrollArea>
                  </details>
                )}
                {selRun.outputs.some((o) => o.port_type === "table") && (
                  <PreviewTable key={selRun.id} versionId={selRun.id} basePath={`/node-runs/${selRun.id}/outputs/table/preview`} />
                )}
              </div>
            ))}
        </div>
      </div>
    </div>
  );
}

export function WorkflowEditor({ workflow, projectId }: { workflow: WorkflowOut; projectId: string }) {
  const registry = useNodeTypes();
  if (registry.error) return <ErrorNotice error={registry.error} />;
  if (!registry.data) return null;
  return (
    <ReactFlowProvider>
      <Editor workflow={workflow} projectId={projectId} />
    </ReactFlowProvider>
  );
}

