"use client";

// Create a decision model from a template. Templates only write an explicit model; the
// preview shows exactly what will be stored before anything is created.
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button, ErrorNotice, Panel, ScrollArea } from "@/components/ui";
import { type DecisionModelOut, type OptimizationModel, apiPost } from "@/lib/api/client";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
type Row = { name: string; value: string; usage: Record<string, string>; max: string; integer: boolean };
type Res = { name: string; capacity: string; unit: string };

const EXAMPLES: Record<string, object> = {
  transportation: {
    template: "transportation",
    quantity_unit: "pallets",
    cost_unit: "$",
    supply: { Leeds: 20, Bristol: 30 },
    demand: { London: 10, Cardiff: 25, York: 15 },
    cost: { Leeds: { London: 8, Cardiff: 6, York: 10 }, Bristol: { London: 9, Cardiff: 12, York: 13 } },
  },
  scheduling: {
    template: "scheduling",
    cost_unit: "$",
    workers: { Ana: 100, Ben: 80, Cy: 120 },
    shifts: { Mon: 2, Tue: 1 },
    max_shifts_per_worker: 1,
    unavailable: [["Ben", "Tue"]],
  },
};

export function NewModel({ projectId, onCreated }: { projectId: string; onCreated: (id: string) => void }) {
  const qc = useQueryClient();
  const [kind, setKind] = useState("resource_allocation");
  const [name, setName] = useState("");
  const [valueUnit, setValueUnit] = useState("$");
  const [resources, setResources] = useState<Res[]>([{ name: "budget", capacity: "20", unit: "$k" }]);
  const [rows, setRows] = useState<Row[]>([
    { name: "ads", value: "3", usage: { budget: "2" }, max: "10", integer: false },
    { name: "events", value: "5", usage: { budget: "4" }, max: "6", integer: false },
  ]);
  const [json, setJson] = useState("");
  const [preview, setPreview] = useState<OptimizationModel | null>(null);
  const [error, setError] = useState<unknown>(null);

  const template = (): object => {
    if (kind !== "resource_allocation") return JSON.parse(json || JSON.stringify(EXAMPLES[kind])) as object;
    return {
      template: "resource_allocation",
      value_unit: valueUnit,
      resources: resources.filter((r) => r.name.trim()).map((r) => ({ name: r.name.trim(), capacity: Number(r.capacity), unit: r.unit })),
      activities: rows
        .filter((r) => r.name.trim())
        .map((r) => ({
          name: r.name.trim(),
          value: Number(r.value),
          usage: Object.fromEntries(Object.entries(r.usage).filter(([k, v]) => v !== "" && resources.some((x) => x.name === k)).map(([k, v]) => [k, Number(v)])),
          ...(r.max !== "" ? { max_qty: Number(r.max) } : {}),
          integer: r.integer,
        })),
    };
  };
  const run = async (create: boolean) => {
    setError(null);
    try {
      const t = template();
      if (!create) {
        setPreview(await apiPost<OptimizationModel>("/decision-templates/preview", t));
        return;
      }
      const m = await apiPost<DecisionModelOut>(`/projects/${projectId}/decision-models`, { name, template: t });
      await qc.invalidateQueries({ queryKey: ["decision-models", projectId] });
      onCreated(m.id);
    } catch (e) {
      setError(e instanceof SyntaxError ? new Error(`The template is not valid JSON: ${e.message}`) : e);
    }
  };
  const setCell = (i: number, patch: Partial<Row>) => setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));

  return (
    <Panel title="New decision model">
      <div className="space-y-3 text-[13px]">
        <div className="grid gap-2 sm:grid-cols-2">
          <label className="block">
            Name
            <input aria-label="Model name" className={cls} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
          </label>
          <label className="block">
            Template
            <select aria-label="Template" className={cls} value={kind} onChange={(e) => (setKind(e.target.value), setPreview(null), setJson(e.target.value === "resource_allocation" ? "" : JSON.stringify(EXAMPLES[e.target.value], null, 2)))}>
              <option value="resource_allocation">Resource allocation (budget, capacity)</option>
              <option value="transportation">Transportation</option>
              <option value="scheduling">Shift scheduling</option>
            </select>
          </label>
        </div>
        {kind === "resource_allocation" ? (
          <>
            <fieldset>
              <legend className="text-[12px] font-semibold text-ink-2">Resources (limits)</legend>
              {resources.map((r, i) => (
                <div key={i} className="mt-1 grid grid-cols-[1fr_1fr_1fr] gap-2">
                  <input aria-label={`Resource ${i + 1} name`} className={cls} value={r.name} onChange={(e) => setResources(resources.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))} />
                  <input aria-label={`Resource ${i + 1} capacity`} type="number" className={cls} value={r.capacity} onChange={(e) => setResources(resources.map((x, j) => (j === i ? { ...x, capacity: e.target.value } : x)))} />
                  <input aria-label={`Resource ${i + 1} unit`} placeholder="unit" className={cls} value={r.unit} onChange={(e) => setResources(resources.map((x, j) => (j === i ? { ...x, unit: e.target.value } : x)))} />
                </div>
              ))}
              <Button className="mt-1" onClick={() => setResources([...resources, { name: "", capacity: "", unit: "" }])}>
                Add resource
              </Button>
            </fieldset>
            <fieldset>
              <legend className="text-[12px] font-semibold text-ink-2">Activities (value per unit, use of each resource per unit)</legend>
              <ScrollArea label="Activities table" className="overflow-x-auto">
                <table className="text-[12px]" aria-label="Activities">
                  <thead className="text-ink-3">
                    <tr>
                      <th scope="col">name</th>
                      <th scope="col">value ({valueUnit})</th>
                      {resources.map((r, i) => (
                        <th key={i} scope="col">
                          uses {r.name || "…"}
                        </th>
                      ))}
                      <th scope="col">max</th>
                      <th scope="col">whole units</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r, i) => (
                      <tr key={i}>
                        <td className="p-0.5">
                          <input aria-label={`Activity ${i + 1} name`} className={cls} value={r.name} onChange={(e) => setCell(i, { name: e.target.value })} />
                        </td>
                        <td className="p-0.5">
                          <input aria-label={`Activity ${i + 1} value`} type="number" className={cls} value={r.value} onChange={(e) => setCell(i, { value: e.target.value })} />
                        </td>
                        {resources.map((res, k) => (
                          <td key={k} className="p-0.5">
                            <input aria-label={`Activity ${i + 1} uses ${res.name}`} type="number" className={cls} value={r.usage[res.name] ?? ""} onChange={(e) => setCell(i, { usage: { ...r.usage, [res.name]: e.target.value } })} />
                          </td>
                        ))}
                        <td className="p-0.5">
                          <input aria-label={`Activity ${i + 1} max`} type="number" className={cls} value={r.max} onChange={(e) => setCell(i, { max: e.target.value })} />
                        </td>
                        <td className="p-0.5 text-center">
                          <input aria-label={`Activity ${i + 1} whole units`} type="checkbox" checked={r.integer} onChange={(e) => setCell(i, { integer: e.target.checked })} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </ScrollArea>
              <div className="mt-1 flex items-center gap-2">
                <Button onClick={() => setRows([...rows, { name: "", value: "", usage: {}, max: "", integer: false }])}>Add activity</Button>
                <label className="flex items-center gap-1 text-[12px]">
                  Value unit
                  <input aria-label="Value unit" className="h-7 w-20 rounded border border-line-strong bg-surface px-1" value={valueUnit} onChange={(e) => setValueUnit(e.target.value)} />
                </label>
              </div>
            </fieldset>
          </>
        ) : (
          <label className="block">
            Template input (JSON)
            <textarea aria-label="Template JSON" rows={12} className="mt-1 w-full rounded border border-line-strong bg-surface p-2 font-mono text-[12px]" value={json} onChange={(e) => setJson(e.target.value)} />
          </label>
        )}
        <div className="flex gap-2">
          <Button onClick={() => void run(false)}>Preview model</Button>
          <Button variant="primary" disabled={!name.trim()} onClick={() => void run(true)}>
            Create
          </Button>
        </div>
        {preview && (
          <div aria-label="Model preview" className="rounded bg-surface-2 p-2 text-[12px]">
            <p>
              {preview.objective.sense === "max" ? "Maximise" : "Minimise"} {preview.objective.description || "the objective"} over {preview.variables.length} variables and {(preview.constraints ?? []).length} constraints:
            </p>
            <ul className="mt-1 list-disc pl-5">
              {(preview.constraints ?? []).slice(0, 12).map((c) => (
                <li key={c.name}>
                  {c.description || c.name}: {Object.entries(c.terms).map(([v, k]) => `${k}·${v}`).join(" + ")} {c.op} {c.rhs} {c.unit}
                </li>
              ))}
            </ul>
          </div>
        )}
        {error != null && <ErrorNotice error={error} />}
      </div>
    </Panel>
  );
}
