"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { Button, ErrorNotice, Notices, Panel, ScrollArea, StateBadge, Tag } from "@/components/ui";
import {
  type ColumnSpec,
  type CsvDialect,
  type SourceInspection,
  type Job,
  type LogicalType,
  type Upload,
  apiPost,
  uploadFile,
} from "@/lib/api/client";
import { keys, useJob } from "@/lib/api/hooks";
import { cellText, formatBytes, shortDigest } from "@/lib/format";

const TYPES: LogicalType[] = ["string", "integer", "float", "decimal", "boolean", "date", "timestamp", "timestamp_tz"];
const ENCODINGS: CsvDialect["encoding"][] = ["utf-8", "utf-16", "latin-1"];
const DELIMITERS = [
  { value: ",", label: "Comma ( , )" },
  { value: ";", label: "Semicolon ( ; )" },
  { value: "\t", label: "Tab" },
  { value: "|", label: "Pipe ( | )" },
];

type Step = "choose" | "uploading" | "configure" | "running";

function specsFrom(ins: SourceInspection): ColumnSpec[] {
  return ins.columns.map((c) => ({
    source_index: c.index,
    name: c.suggested_name,
    logical_type: c.suggested_type,
    precision: c.precision ?? (c.suggested_type === "decimal" ? 18 : null),
    scale: c.scale ?? (c.suggested_type === "decimal" ? 2 : null),
    unit: null,
    include: true,
  }));
}

function baseName(fileName: string) {
  return fileName.replace(/\.[^.]+$/, "").slice(0, 120) || "dataset";
}

function JobProgress({ job, onDone }: { job: Job; onDone: (j: Job) => void }) {
  const polled = useJob(job.id);
  const current = polled.data ?? job;
  const fired = useRef(false);
  useEffect(() => {
    if (current.state === "succeeded" && !fired.current) {
      fired.current = true;
      onDone(current);
    }
  }, [current, onDone]);
  return (
    <div className="space-y-2" aria-live="polite">
      <div className="flex items-center gap-2 text-[13px]">
        <span className="text-ink-2">Import job</span>
        <StateBadge state={current.state} extra={current.cancel_requested && current.state === "running" ? "cancel requested" : undefined} />
        <span className="font-mono text-[11px] text-ink-3">{current.id}</span>
      </div>
      {current.state === "failed" && (
        <div role="alert" className="rounded-md border border-danger/40 bg-danger-soft p-3 text-[13px]">
          <p className="font-semibold text-danger">{current.error_message}</p>
          <p className="font-mono text-[11px] text-ink-2">{current.error_code}</p>
          {Array.isArray(current.error_details?.first_lines) && (
            <p className="mt-1 text-ink-2">First rejected source lines: {(current.error_details.first_lines as number[]).join(", ")}</p>
          )}
        </div>
      )}
    </div>
  );
}

export function ImportWizard({ projectId, onClose }: { projectId: string; onClose: () => void }) {
  const router = useRouter();
  const qc = useQueryClient();
  const [step, setStep] = useState<Step>("choose");
  const [error, setError] = useState<unknown>(null);
  const [upload, setUpload] = useState<Upload | null>(null);
  const [inspection, setInspection] = useState<SourceInspection | null>(null);
  const [specs, setSpecs] = useState<ColumnSpec[]>([]);
  const [datasetName, setDatasetName] = useState("");
  const [onRowError, setOnRowError] = useState<"reject_rows" | "fail">("reject_rows");
  const [job, setJob] = useState<Job | null>(null);
  const [busy, setBusy] = useState(false);
  const [dialectDraft, setDialectDraft] = useState<{
    encoding: CsvDialect["encoding"];
    delimiter: string;
    has_header: boolean;
    skip_rows: number;
  }>({
    encoding: "utf-8",
    delimiter: ",",
    has_header: true,
    skip_rows: 0,
  });

  const [sheetDraft, setSheetDraft] = useState<{ sheet: string; header_row: number }>({ sheet: "", header_row: 1 });

  const applyInspection = (ins: SourceInspection) => {
    setInspection(ins);
    setSpecs(specsFrom(ins));
    if (ins.dialect) {
      setDialectDraft({
        encoding: ins.dialect.encoding ?? "utf-8",
        delimiter: ins.dialect.delimiter ?? ",",
        has_header: ins.dialect.has_header ?? true,
        skip_rows: ins.dialect.skip_rows ?? 0,
      });
    }
    if (ins.xlsx) setSheetDraft({ sheet: ins.xlsx.sheet ?? "", header_row: ins.xlsx.header_row ?? 1 });
  };

  const onFile = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    setStep("uploading");
    try {
      const up = await uploadFile(projectId, file);
      setUpload(up);
      setDatasetName(baseName(up.display_name));
      if (up.inspection) applyInspection(up.inspection);
      setStep("configure");
    } catch (e) {
      setError(e);
      setStep("choose");
    }
  };

  const reinspect = async () => {
    if (!upload) return;
    setBusy(true);
    setError(null);
    try {
      const body =
        upload.source_format === "xlsx"
          ? { xlsx: { sheet: sheetDraft.sheet || null, header_row: sheetDraft.header_row } }
          : { dialect: dialectDraft };
      const ins = await apiPost<SourceInspection>(`/uploads/${upload.id}/inspect`, body);
      applyInspection(ins);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  const startImport = async () => {
    if (!upload || !inspection) return;
    setBusy(true);
    setError(null);
    try {
      const j = await apiPost<Job>(`/projects/${projectId}/datasets/import`, {
        upload_id: upload.id,
        dataset_name: datasetName.trim(),
        options: {
          format: inspection.format,
          dialect: inspection.dialect ?? null,
          xlsx: inspection.xlsx ?? null,
          columns: specs,
          on_row_error: onRowError,
        },
      });
      setJob(j);
      setStep("running");
      void qc.invalidateQueries({ queryKey: keys.jobs(projectId) });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  const update = (i: number, patch: Partial<ColumnSpec>) =>
    setSpecs((prev) => prev.map((s, idx) => (idx === i ? { ...s, ...patch } : s)));

  return (
    <Panel
      title="Import data"
      actions={
        <Button variant="ghost" onClick={onClose}>
          Close
        </Button>
      }
    >
      <ol className="mb-4 flex gap-4 text-[12px] text-ink-3" aria-label="Import steps">
        {["Choose file", "Confirm schema", "Snapshot & profile"].map((label, i) => {
          const idx = step === "choose" || step === "uploading" ? 0 : step === "configure" ? 1 : 2;
          return (
            <li key={label} aria-current={i === idx ? "step" : undefined} className={i === idx ? "font-semibold text-ink" : ""}>
              {i + 1}. {label}
            </li>
          );
        })}
      </ol>

      {error !== null && (
        <div className="mb-3">
          <ErrorNotice error={error} />
        </div>
      )}

      {(step === "choose" || step === "uploading") && (
        <div className="space-y-2">
          <label htmlFor="csv-file" className="block text-[12px] font-semibold text-ink-2">
            Data file (.csv, .tsv, .txt, .xlsx, .parquet — up to 100 MiB)
          </label>
          <input
            id="csv-file"
            type="file"
            accept=".csv,.tsv,.txt,.xlsx,.parquet"
            disabled={step === "uploading"}
            onChange={(e) => void onFile(e.target.files?.[0])}
            className="block text-[13px] file:mr-3 file:h-8 file:rounded-md file:border file:border-line-strong file:bg-surface file:px-3 file:text-ink"
          />
          {step === "uploading" && <p role="status" className="text-ink-3">Uploading and inspecting…</p>}
          <p className="text-[12px] text-ink-3">
            The original bytes are stored unchanged and checksummed. Nothing is imported until you confirm the schema.
          </p>
        </div>
      )}

      {step === "configure" && upload && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-2 text-[12px] text-ink-2">
            <span className="font-semibold text-ink">{upload.display_name}</span>
            <Tag>{formatBytes(upload.byte_size)}</Tag>
            <Tag>{shortDigest(upload.digest)}</Tag>
            <Tag tone="accent">{upload.source_format.toUpperCase()}</Tag>
          </div>

          {upload.source_format === "xlsx" && (
            <fieldset className="flex flex-wrap items-end gap-3 rounded-md border border-line p-3">
              <legend className="px-1 text-[12px] font-semibold text-ink-2">Worksheet</legend>
              <label className="text-[12px] text-ink-2">
                Sheet
                <select
                  className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink"
                  value={sheetDraft.sheet}
                  onChange={(e) => setSheetDraft((d) => ({ ...d, sheet: e.target.value }))}
                >
                  {(inspection?.sheets ?? []).map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
              <label className="text-[12px] text-ink-2">
                Header row
                <input
                  type="number"
                  min={1}
                  max={1000}
                  value={sheetDraft.header_row}
                  onChange={(e) => setSheetDraft((d) => ({ ...d, header_row: Math.max(1, Number(e.target.value) || 1) }))}
                  className="mt-1 block h-8 w-20 rounded-md border border-line-strong bg-surface px-2 text-ink"
                />
              </label>
              <Button onClick={() => void reinspect()} disabled={busy}>
                Re-inspect
              </Button>
              <p className="basis-full text-[12px] text-ink-3">
                Formulas are not evaluated: cell values cached by the spreadsheet application are used. Macros never run.
              </p>
            </fieldset>
          )}
          {upload.source_format === "parquet" && inspection?.total_rows != null && (
            <p className="text-[12px] text-ink-2">Parquet file with {inspection.total_rows.toLocaleString()} rows; types read from its schema.</p>
          )}
          {upload.source_format === "csv" && (
          <fieldset className="flex flex-wrap items-end gap-3 rounded-md border border-line p-3">
            <legend className="px-1 text-[12px] font-semibold text-ink-2">Dialect</legend>
            <label className="text-[12px] text-ink-2">
              Encoding
              <select
                className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink"
                value={dialectDraft.encoding}
                onChange={(e) => setDialectDraft((d) => ({ ...d, encoding: e.target.value as CsvDialect["encoding"] }))}
              >
                {ENCODINGS.map((enc) => (
                  <option key={enc} value={enc}>
                    {enc}
                  </option>
                ))}
              </select>
            </label>
            <label className="text-[12px] text-ink-2">
              Delimiter
              <select
                className="mt-1 block h-8 rounded-md border border-line-strong bg-surface px-2 text-ink"
                value={dialectDraft.delimiter}
                onChange={(e) => setDialectDraft((d) => ({ ...d, delimiter: e.target.value }))}
              >
                {DELIMITERS.map((d) => (
                  <option key={d.label} value={d.value}>
                    {d.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex h-8 items-center gap-2 text-[12px] text-ink-2">
              <input
                type="checkbox"
                checked={dialectDraft.has_header}
                onChange={(e) => setDialectDraft((d) => ({ ...d, has_header: e.target.checked }))}
              />
              First row is a header
            </label>
            <label className="text-[12px] text-ink-2">
              Skip leading lines
              <input
                type="number"
                min={0}
                max={10000}
                value={dialectDraft.skip_rows}
                onChange={(e) => setDialectDraft((d) => ({ ...d, skip_rows: Math.max(0, Number(e.target.value) || 0) }))}
                className="mt-1 block h-8 w-20 rounded-md border border-line-strong bg-surface px-2 text-ink"
              />
            </label>
            <Button onClick={() => void reinspect()} disabled={busy}>
              Re-inspect
            </Button>
          </fieldset>
          )}

          {!inspection && upload.inspection_error && (
            <ErrorNotice error={new Error(`${upload.inspection_error.message} Choose the encoding/delimiter and re-inspect.`)} />
          )}

          {inspection && (
            <>
              <p className="text-[12px] text-ink-3">{inspection.inference_note}</p>
              <Notices items={inspection.warnings ?? []} />
              <ScrollArea label="Column schema table" className="max-h-[420px] overflow-auto rounded-md border border-line">
                <table className="data-table" aria-label="Confirm column schema">
                  <thead>
                    <tr>
                      <th scope="col">Include</th>
                      <th scope="col">#</th>
                      <th scope="col">Source header</th>
                      <th scope="col">Detected</th>
                      <th scope="col">Name</th>
                      <th scope="col">Type</th>
                      <th scope="col">Precision / scale</th>
                      <th scope="col">Unit (optional)</th>
                      <th scope="col">Sample values</th>
                    </tr>
                  </thead>
                  <tbody>
                    {specs.map((s, i) => {
                      const col = inspection.columns[i];
                      const samples = inspection.sample_rows.slice(0, 3).map((r: (string | null)[]) => r[i]);
                      return (
                        <tr key={s.source_index}>
                          <td>
                            <input
                              type="checkbox"
                              aria-label={`Include column ${s.name}`}
                              checked={s.include ?? true}
                              onChange={(e) => update(i, { include: e.target.checked })}
                            />
                          </td>
                          <td className="num text-ink-3">{s.source_index + 1}</td>
                          <td className="font-mono text-[12px]">{col?.source_name}</td>
                          <td className="font-mono text-[11px] text-ink-3">{col?.detected_physical_type}</td>
                          <td>
                            <input
                              aria-label={`Name for column ${s.source_index + 1}`}
                              value={s.name}
                              maxLength={128}
                              onChange={(e) => update(i, { name: e.target.value })}
                              className="h-7 w-40 rounded border border-line-strong bg-surface px-1.5 text-ink"
                            />
                          </td>
                          <td>
                            <select
                              aria-label={`Type for column ${s.name}`}
                              value={s.logical_type}
                              onChange={(e) => {
                                const t = e.target.value as LogicalType;
                                update(i, {
                                  logical_type: t,
                                  precision: t === "decimal" ? (s.precision ?? 18) : null,
                                  scale: t === "decimal" ? (s.scale ?? 2) : null,
                                });
                              }}
                              className="h-7 rounded border border-line-strong bg-surface px-1 text-ink"
                            >
                              {TYPES.map((t) => (
                                <option key={t} value={t}>
                                  {t}
                                </option>
                              ))}
                            </select>
                          </td>
                          <td>
                            {s.logical_type === "decimal" ? (
                              <span className="flex gap-1">
                                <input
                                  aria-label={`Precision for ${s.name}`}
                                  type="number"
                                  min={1}
                                  max={38}
                                  value={s.precision ?? 18}
                                  onChange={(e) => update(i, { precision: Number(e.target.value) })}
                                  className="h-7 w-14 rounded border border-line-strong bg-surface px-1 text-ink"
                                />
                                <input
                                  aria-label={`Scale for ${s.name}`}
                                  type="number"
                                  min={0}
                                  max={38}
                                  value={s.scale ?? 2}
                                  onChange={(e) => update(i, { scale: Number(e.target.value) })}
                                  className="h-7 w-14 rounded border border-line-strong bg-surface px-1 text-ink"
                                />
                              </span>
                            ) : (
                              <span className="text-ink-3">—</span>
                            )}
                          </td>
                          <td>
                            <input
                              aria-label={`Unit for ${s.name}`}
                              value={s.unit ?? ""}
                              maxLength={64}
                              placeholder="e.g. USD, kg"
                              onChange={(e) => update(i, { unit: e.target.value || null })}
                              className="h-7 w-24 rounded border border-line-strong bg-surface px-1.5 text-ink"
                            />
                          </td>
                          <td className="max-w-[220px] truncate font-mono text-[11px] text-ink-2">
                            {samples.map((v: string | null | undefined) => (v === null || v === undefined ? "∅" : cellText(v))).join(" · ")}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </ScrollArea>

              <div className="flex flex-wrap items-end gap-4">
                <label className="text-[12px] font-semibold text-ink-2">
                  Dataset name
                  <input
                    value={datasetName}
                    maxLength={120}
                    onChange={(e) => setDatasetName(e.target.value)}
                    className="mt-1 block h-8 w-64 rounded-md border border-line-strong bg-surface px-2 font-normal text-ink"
                  />
                </label>
                <fieldset className="text-[12px] text-ink-2">
                  <legend className="font-semibold">Rows that fail parsing or type casting</legend>
                  <label className="mr-3 inline-flex items-center gap-1.5">
                    <input type="radio" name="on-row-error" checked={onRowError === "reject_rows"} onChange={() => setOnRowError("reject_rows")} />
                    Exclude and keep line-numbered evidence
                  </label>
                  <label className="inline-flex items-center gap-1.5">
                    <input type="radio" name="on-row-error" checked={onRowError === "fail"} onChange={() => setOnRowError("fail")} />
                    Fail the import
                  </label>
                </fieldset>
                <Button variant="primary" onClick={() => void startImport()} disabled={busy || !datasetName.trim()}>
                  Import and create snapshot
                </Button>
              </div>
            </>
          )}
        </div>
      )}

      {step === "running" && job && (
        <JobProgress
          job={job}
          onDone={(j) => {
            void qc.invalidateQueries({ queryKey: keys.datasets(projectId) });
            const datasetId = j.result?.dataset_id;
            if (typeof datasetId === "string") router.push(`/projects/${projectId}/datasets/${datasetId}`);
          }}
        />
      )}
    </Panel>
  );
}
