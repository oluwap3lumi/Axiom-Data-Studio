"use client";

import { Handle, type Node, type NodeProps, Position } from "@xyflow/react";
import { memo } from "react";

import type { NodeSpec, NodeTypeInfo } from "@/lib/api/client";

export type AxiomNodeData = {
  spec: NodeSpec;
  info: NodeTypeInfo | undefined;
  status?: string;
  issues?: number;
  rowsOut?: number | null;
  cacheHit?: boolean;
};
export type AxiomNode = Node<AxiomNodeData, "axiom">;

const STATUS_RING: Record<string, string> = {
  succeeded: "border-ok",
  failed: "border-danger",
  running: "border-accent",
  pending: "border-line-strong",
  skipped: "border-warn",
  cancelled: "border-line-strong",
  interrupted: "border-warn",
};

const PORT_COLOR: Record<string, string> = {
  table: "var(--chart-1)",
  profile: "var(--chart-pos)",
  quality_report: "var(--chart-neg)",
  file: "var(--ink-3)",
  statistical_result: "var(--accent)",
};

function NodeCardImpl({ data, selected }: NodeProps<AxiomNode>) {
  const info = data.info;
  const inputs = info?.inputs ?? [];
  const outputs = info?.outputs ?? [];
  const rows = Math.max(inputs.length, outputs.length, 1);
  const ring = data.issues ? "border-danger" : (data.status && STATUS_RING[data.status]) || "border-line-strong";
  return (
    <div
      className={`min-w-[190px] rounded-md border-2 bg-surface text-ink shadow-sm ${ring} ${selected ? "outline outline-2 outline-offset-2 outline-[var(--focus)]" : ""}`}
      style={{ minHeight: 46 + rows * 22 }}
    >
      <div className="flex items-center justify-between gap-2 border-b border-line px-2 py-1">
        <span className="truncate text-[12px] font-semibold">{info?.title ?? data.spec.type}</span>
        <span className="font-mono text-[10px] text-ink-3">{data.spec.id}</span>
      </div>
      <div className="relative px-2 py-1 text-[10px] text-ink-3" style={{ height: rows * 22 }}>
        {inputs.map((p, i) => (
          <div key={`in-${p.name}`} className="absolute left-2" style={{ top: 4 + i * 22 }}>
            {p.name}
          </div>
        ))}
        {outputs.map((p, i) => (
          <div key={`out-${p.name}`} className="absolute right-2" style={{ top: 4 + i * 22 }}>
            {p.name}
          </div>
        ))}
      </div>
      <div className="flex items-center gap-1 border-t border-line px-2 py-0.5 text-[10px]">
        {data.issues ? <span className="font-semibold text-danger">{data.issues} issue{data.issues > 1 ? "s" : ""}</span> : null}
        {data.status && <span className="uppercase text-ink-2">{data.status}</span>}
        {data.cacheHit && <span className="text-accent">cached</span>}
        {data.rowsOut != null && <span className="ml-auto text-ink-3">{data.rowsOut.toLocaleString()} rows</span>}
      </div>
      {inputs.map((p, i) => (
        <Handle
          key={`h-in-${p.name}`}
          id={p.name}
          type="target"
          position={Position.Left}
          style={{ top: 38 + 11 + i * 22, background: PORT_COLOR[p.port_type] ?? "var(--ink-3)", width: 10, height: 10 }}
          role="img"
          aria-label={`${p.name} input (${p.port_type})`}
        />
      ))}
      {outputs.map((p, i) => (
        <Handle
          key={`h-out-${p.name}`}
          id={p.name}
          type="source"
          position={Position.Right}
          style={{ top: 38 + 11 + i * 22, background: PORT_COLOR[p.port_type] ?? "var(--ink-3)", width: 10, height: 10 }}
          role="img"
          aria-label={`${p.name} output (${p.port_type})`}
        />
      ))}
    </div>
  );
}

export const NodeCard = memo(NodeCardImpl);
