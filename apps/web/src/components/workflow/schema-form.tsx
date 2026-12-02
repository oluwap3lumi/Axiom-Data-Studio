"use client";

// Form generated from a node's JSON Schema (Pydantic `model_json_schema`). Supports $ref/$defs,
// optional (anyOf null), enums/consts, primitives, arrays of primitives and arrays of objects.
// Column-like fields offer pickers from the inferred input schemas. Values are validated
// server-side; this form never evaluates anything.
import { useState } from "react";

import { Button } from "@/components/ui";

export type JsonSchema = {
  type?: string | string[];
  title?: string;
  description?: string;
  enum?: unknown[];
  const?: unknown;
  default?: unknown;
  items?: JsonSchema;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  anyOf?: JsonSchema[];
  $ref?: string;
  $defs?: Record<string, JsonSchema>;
  minimum?: number;
  maximum?: number;
};

export type ColumnContext = Record<string, string[]>; // input port -> column names
type Json = unknown;

const COLUMN_KEYS = new Set(["column", "columns", "group_by", "keys", "source"]);

function resolve(schema: JsonSchema, root: JsonSchema): { schema: JsonSchema; nullable: boolean } {
  let s = schema;
  let nullable = false;
  for (let i = 0; i < 5; i++) {
    if (s.$ref) {
      const name = s.$ref.split("/").pop() ?? "";
      s = { ...(root.$defs?.[name] ?? {}), title: s.title ?? root.$defs?.[name]?.title, description: s.description ?? root.$defs?.[name]?.description };
      continue;
    }
    if (s.anyOf) {
      const nonNull = s.anyOf.filter((a) => a.type !== "null");
      nullable = nonNull.length < s.anyOf.length;
      if (nonNull.length === 1 && nonNull[0]) {
        s = { ...nonNull[0], title: s.title, description: s.description, default: s.default };
        continue;
      }
      return { schema: { ...s, type: undefined }, nullable };
    }
    break;
  }
  return { schema: s, nullable };
}

function label(key: string, s: JsonSchema): string {
  return s.title ?? key.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
}

function columnsFor(key: string, ctx: ColumnContext): string[] | null {
  if (key === "left" && ctx.left) return ctx.left;
  if (key === "right" && ctx.right) return ctx.right;
  if (!COLUMN_KEYS.has(key)) return null;
  const first = Object.values(ctx)[0];
  return first ?? null;
}

const inputCls = "h-7 w-full rounded border border-line-strong bg-surface px-1.5 text-[12px] text-ink";

function AnyInput({ value, onChange, id }: { value: Json; onChange: (v: Json) => void; id: string }) {
  const text = value === undefined || value === null ? "" : typeof value === "string" ? value : JSON.stringify(value);
  return (
    <input
      id={id}
      className={inputCls}
      value={text}
      placeholder="value (numbers, true/false or text)"
      onChange={(e) => {
        const raw = e.target.value;
        if (raw === "") return onChange(null);
        try {
          const parsed: unknown = JSON.parse(raw);
          onChange(typeof parsed === "object" ? raw : parsed);
        } catch {
          onChange(raw);
        }
      }}
    />
  );
}

function Field({
  name,
  schema,
  root,
  value,
  onChange,
  ctx,
  path,
}: {
  name: string;
  schema: JsonSchema;
  root: JsonSchema;
  value: Json;
  onChange: (v: Json) => void;
  ctx: ColumnContext;
  path: string;
}) {
  const { schema: s, nullable } = resolve(schema, root);
  const id = `f-${path}`;
  const type = Array.isArray(s.type) ? s.type.find((t) => t !== "null") : s.type;
  const cols = columnsFor(name, ctx);

  if (s.enum || s.const !== undefined) {
    const options = s.enum ?? [s.const];
    return (
      <select id={id} className={inputCls} value={value === undefined || value === null ? "" : String(value)} onChange={(e) => onChange(e.target.value === "" ? null : e.target.value)}>
        {(nullable || value === undefined) && <option value="">—</option>}
        {options.map((o) => (
          <option key={String(o)} value={String(o)}>
            {String(o)}
          </option>
        ))}
      </select>
    );
  }
  if (type === "boolean") {
    return <input id={id} type="checkbox" checked={Boolean(value ?? s.default)} onChange={(e) => onChange(e.target.checked)} />;
  }
  if (type === "integer" || type === "number") {
    return (
      <input
        id={id}
        type="number"
        className={inputCls}
        value={value === undefined || value === null ? "" : String(value)}
        step={type === "integer" ? 1 : "any"}
        min={s.minimum}
        max={s.maximum}
        onChange={(e) => onChange(e.target.value === "" ? (nullable ? null : undefined) : Number(e.target.value))}
      />
    );
  }
  if (type === "string") {
    if (cols) {
      return (
        <select id={id} className={inputCls} value={typeof value === "string" ? value : ""} onChange={(e) => onChange(e.target.value || (nullable ? null : ""))}>
          <option value="">Choose column…</option>
          {cols.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </select>
      );
    }
    return <input id={id} className={inputCls} value={typeof value === "string" ? value : ""} onChange={(e) => onChange(e.target.value === "" && nullable ? null : e.target.value)} />;
  }
  if (type === "array" && s.items) {
    const item = resolve(s.items, root).schema;
    const list = Array.isArray(value) ? (value as Json[]) : [];
    const itemType = Array.isArray(item.type) ? item.type[0] : item.type;
    if (itemType === "string" && cols) {
      return (
        <div className="flex max-h-36 flex-wrap gap-x-3 gap-y-1 overflow-auto rounded border border-line p-1.5" role="group" aria-labelledby={`${id}-label`}>
          {cols.map((c) => (
            <label key={c} className="inline-flex items-center gap-1 text-[12px]">
              <input type="checkbox" checked={list.includes(c)} onChange={(e) => onChange(e.target.checked ? [...list, c] : list.filter((x) => x !== c))} />
              {c}
            </label>
          ))}
        </div>
      );
    }
    if (itemType === "object" || item.properties) {
      return (
        <div className="space-y-2">
          {list.map((entry, i) => (
            <div key={i} className="rounded border border-line p-2">
              <ObjectFields schema={item} root={root} value={(entry ?? {}) as Record<string, Json>} onChange={(v) => onChange(list.map((x, j) => (j === i ? v : x)))} ctx={ctx} path={`${path}-${i}`} />
              <Button variant="ghost" className="mt-1 h-6 px-2 text-[11px]" onClick={() => onChange(list.filter((_, j) => j !== i))}>
                Remove
              </Button>
            </div>
          ))}
          <Button className="h-6 px-2 text-[11px]" onClick={() => onChange([...list, {}])}>
            Add {label(name, s).replace(/s$/, "").toLowerCase()}
          </Button>
        </div>
      );
    }
    return (
      <textarea
        id={id}
        rows={3}
        className="w-full rounded border border-line-strong bg-surface px-1.5 py-1 font-mono text-[12px] text-ink"
        placeholder="one value per line"
        value={list.map((v) => (typeof v === "string" ? v : JSON.stringify(v))).join("\n")}
        onChange={(e) =>
          onChange(
            e.target.value
              .split("\n")
              .map((x) => x.trim())
              .filter(Boolean)
              .map((x) => {
                try {
                  const parsed: unknown = JSON.parse(x);
                  return typeof parsed === "object" ? x : parsed;
                } catch {
                  return x;
                }
              }),
          )
        }
      />
    );
  }
  if (type === "object" || s.properties) {
    return <ObjectFields schema={s} root={root} value={(value ?? {}) as Record<string, Json>} onChange={onChange} ctx={ctx} path={path} />;
  }
  return <AnyInput id={id} value={value} onChange={onChange} />;
}

function ObjectFields({
  schema,
  root,
  value,
  onChange,
  ctx,
  path,
}: {
  schema: JsonSchema;
  root: JsonSchema;
  value: Record<string, Json>;
  onChange: (v: Record<string, Json>) => void;
  ctx: ColumnContext;
  path: string;
}) {
  const required = new Set(schema.required ?? []);
  return (
    <div className="space-y-2">
      {Object.entries(schema.properties ?? {}).map(([key, prop]) => {
        const { schema: r } = resolve(prop, root);
        const id = `f-${path}-${key}`;
        return (
          <div key={key}>
            <label id={`${id}-label`} htmlFor={id} className="mb-0.5 block text-[11px] font-semibold text-ink-2">
              {/* A $ref'd object's title is its class name (e.g. "VariableRef"): label by field name instead. */}
              {label(key, prop.$ref ? { ...r, title: prop.title } : r)}
              {required.has(key) && <span className="text-danger"> *</span>}
            </label>
            <Field
              name={key}
              schema={prop}
              root={root}
              value={value[key]}
              onChange={(v) => {
                onChange(
                  v === undefined
                    ? Object.fromEntries(Object.entries(value).filter(([k]) => k !== key))
                    : { ...value, [key]: v },
                );
              }}
              ctx={ctx}
              path={`${path}-${key}`}
            />
            {r.description && <p className="mt-0.5 text-[11px] leading-snug text-ink-3">{r.description}</p>}
          </div>
        );
      })}
    </div>
  );
}

export function SchemaForm({
  schema,
  value,
  onChange,
  ctx,
  formId,
}: {
  schema: JsonSchema;
  value: Record<string, Json>;
  onChange: (v: Record<string, Json>) => void;
  ctx: ColumnContext;
  formId: string;
}) {
  const [raw, setRaw] = useState(false);
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="space-y-2">
      <div className="flex justify-end">
        <button
          type="button"
          className="text-[11px] text-accent hover:underline"
          onClick={() => {
            setRaw(!raw);
            setText(JSON.stringify(value, null, 2));
            setError(null);
          }}
        >
          {raw ? "Form view" : "Edit as JSON"}
        </button>
      </div>
      {raw ? (
        <div>
          <textarea
            aria-label="Node configuration JSON"
            rows={12}
            className="w-full rounded border border-line-strong bg-surface p-2 font-mono text-[12px] text-ink"
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              try {
                const parsed: unknown = JSON.parse(e.target.value);
                if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
                  onChange(parsed as Record<string, Json>);
                  setError(null);
                } else setError("Configuration must be a JSON object.");
              } catch {
                setError("Invalid JSON.");
              }
            }}
          />
          {error && <p className="text-[11px] text-danger">{error}</p>}
        </div>
      ) : (
        <ObjectFields schema={schema} root={schema} value={value} onChange={onChange} ctx={ctx} path={formId} />
      )}
    </div>
  );
}

/** Top-level schema defaults merged under ``value`` (so the form shows what will run). */
export function withDefaults(schema: JsonSchema, value: Record<string, Json>): Record<string, Json> {
  const out: Record<string, Json> = {};
  for (const [key, prop] of Object.entries(schema.properties ?? {})) {
    if (prop.default !== undefined && prop.default !== null) out[key] = prop.default;
  }
  return { ...out, ...value };
}

