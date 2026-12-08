"use client";

// Read-only drawing of the user-authored causal graph: nodes placed in layers by longest
// path from the roots (a DAG has a topological order); latent nodes dashed; treatment and
// outcome emphasised. Editing happens in the form; the drawing has a text alternative.
type Node = { name: string; observed: boolean };
type Edge = { source: string; target: string };

const W = 132;
const H = 34;
const GAP_X = 70;
const GAP_Y = 22;
const ARC = 44; // headroom for arrows that skip a layer (drawn as arcs above the nodes)

function layers(nodes: Node[], edges: Edge[]): Map<string, number> | null {
  const level = new Map(nodes.map((n) => [n.name, 0]));
  // Bellman-style relaxation; more than |V| rounds of change means a cycle.
  for (let round = 0; round <= nodes.length; round++) {
    let changed = false;
    for (const e of edges) {
      const next = (level.get(e.source) ?? 0) + 1;
      if (next > (level.get(e.target) ?? 0)) {
        level.set(e.target, next);
        changed = true;
      }
    }
    if (!changed) return level;
  }
  return null;
}

export function DagView({ nodes, edges, treatment, outcome }: { nodes: Node[]; edges: Edge[]; treatment?: string; outcome?: string }) {
  const lv = layers(nodes, edges);
  if (nodes.length === 0) return <p className="text-[12px] text-ink-3">Add variables to draw the graph.</p>;
  if (!lv) return <p className="text-[12px] text-danger">The graph has a cycle; a causal graph must be acyclic.</p>;
  const cols = new Map<number, string[]>();
  for (const n of nodes) cols.set(lv.get(n.name) ?? 0, [...(cols.get(lv.get(n.name) ?? 0) ?? []), n.name]);
  const pos = new Map<string, { x: number; y: number }>();
  const maxRows = Math.max(...[...cols.values()].map((c) => c.length));
  for (const [c, names] of cols) {
    const offset = ((maxRows - names.length) * (H + GAP_Y)) / 2;
    names.forEach((name, i) => pos.set(name, { x: 16 + c * (W + GAP_X), y: ARC + 16 + offset + i * (H + GAP_Y) }));
  }
  const width = 32 + (Math.max(...cols.keys()) + 1) * (W + GAP_X) - GAP_X;
  const height = ARC + 32 + maxRows * (H + GAP_Y) - GAP_Y;
  const latent = new Set(nodes.filter((n) => !n.observed).map((n) => n.name));
  const label = `Causal graph: ${edges.map((e) => `${e.source} causes ${e.target}`).join("; ")}.${latent.size ? ` Unobserved: ${[...latent].join(", ")}.` : ""}`;
  return (
    <svg role="img" aria-label={label} viewBox={`0 0 ${width} ${height}`} width={width} height={height} className="h-auto max-w-full">
      <defs>
        <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M0,0 L10,5 L0,10 z" fill="var(--color-ink-3)" />
        </marker>
      </defs>
      {edges.map((e) => {
        const a = pos.get(e.source);
        const b = pos.get(e.target);
        if (!a || !b) return null;
        const x1 = a.x + W;
        const y1 = a.y + H / 2;
        const x2 = b.x - 2;
        const y2 = b.y + H / 2;
        const back = x2 <= x1;
        const skips = (lv.get(e.target) ?? 0) - (lv.get(e.source) ?? 0) > 1;
        const top = Math.min(a.y, b.y) - ARC + 6;
        const d = skips
          ? `M${a.x + W / 2},${a.y} C${a.x + W / 2},${top} ${b.x + W / 2},${top} ${b.x + W / 2},${b.y - 2}`
          : back ? `M${a.x + W / 2},${a.y + H} C${a.x + W / 2},${a.y + H + 40} ${b.x + W / 2},${b.y + H + 40} ${b.x + W / 2},${b.y + H + 2}` : `M${x1},${y1} C${x1 + GAP_X / 2},${y1} ${x2 - GAP_X / 2},${y2} ${x2},${y2}`;
        const hidden = latent.has(e.source) || latent.has(e.target);
        return <path key={`${e.source}-${e.target}`} d={d} fill="none" stroke="var(--color-ink-3)" strokeWidth={1.5} strokeDasharray={hidden ? "4 3" : undefined} markerEnd="url(#arrow)" />;
      })}
      {nodes.map((n) => {
        const p = pos.get(n.name);
        if (!p) return null;
        const role = n.name === treatment ? "treatment" : n.name === outcome ? "outcome" : null;
        return (
          <g key={n.name}>
            <rect x={p.x} y={p.y} width={W} height={H} rx={6} fill={role ? "var(--color-accent-soft)" : "var(--color-surface)"} stroke={role ? "var(--color-accent)" : "var(--color-line-strong)"} strokeWidth={role ? 2 : 1} strokeDasharray={n.observed ? undefined : "4 3"} />
            <text x={p.x + W / 2} y={p.y + (role ? 14 : H / 2 + 4)} textAnchor="middle" fontSize={12} fill="var(--color-ink)">
              {n.name.length > 18 ? `${n.name.slice(0, 17)}…` : n.name}
            </text>
            {role && (
              <text x={p.x + W / 2} y={p.y + 27} textAnchor="middle" fontSize={10} fill="var(--color-ink-3)">
                {role}
              </text>
            )}
            {!n.observed && (
              <text x={p.x + W / 2} y={p.y + H + 11} textAnchor="middle" fontSize={10} fill="var(--color-ink-3)">
                unobserved
              </text>
            )}
          </g>
        );
      })}
    </svg>
  );
}
