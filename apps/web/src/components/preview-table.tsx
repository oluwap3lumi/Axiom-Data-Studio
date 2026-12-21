"use client";

import { createColumnHelper, tableFeatures, useTable } from "@tanstack/react-table";
import { useMemo, useState } from "react";

import { Button, ErrorNotice, Loading, ScrollArea } from "@/components/ui";
import { usePreview } from "@/lib/api/hooks";
import { cellText, formatCount } from "@/lib/format";

type Row = unknown[];
const features = tableFeatures({});
const helper = createColumnHelper<typeof features, Row>();
const EMPTY: Row[] = [];
const PAGE_SIZES = [50, 100, 250];
const NUMERIC = new Set(["integer", "float", "decimal"]);

/** Server-paginated, bounded preview of an immutable snapshot (source row order). */
export function PreviewTable({ versionId, basePath }: { versionId: string; basePath?: string }) {
  const [pageSize, setPageSize] = useState(100);
  const [page, setPage] = useState(0);
  const preview = usePreview(versionId, page * pageSize, pageSize, basePath);
  const data = preview.data;

  const columns = useMemo(
    () =>
      (data?.columns ?? []).map((name, i) =>
        helper.accessor((row) => row[i], {
          id: `${i}:${name}`,
          header: () => (
            <span>
              {name}
              <span className="ml-1 font-mono text-[10px] font-normal text-ink-3">{data?.logical_types[i]}</span>
            </span>
          ),
          cell: (info) => {
            const v = info.getValue();
            return v === null || v === undefined ? <span className="null-cell">null</span> : cellText(v);
          },
        }),
      ),
    [data?.columns, data?.logical_types],
  );
  const rows = data?.rows ?? EMPTY;
  const table = useTable({ features, columns, data: rows });

  if (preview.isPending) return <Loading />;
  if (preview.error) return <ErrorNotice error={preview.error} onRetry={() => preview.refetch()} />;
  if (!data) return null;
  const total = data.total_rows;
  const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
  const types = data.logical_types;

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-ink-2">
        <span>
          Rows {total === 0 ? 0 : formatCount(page * pageSize + 1)}–{formatCount(Math.min(total, (page + 1) * pageSize))} of{" "}
          {formatCount(total)} · source order · exact values (not sampled)
        </span>
        <span className="flex items-center gap-2">
          <label className="flex items-center gap-1">
            Page size
            <select
              value={pageSize}
              onChange={(e) => {
                setPageSize(Number(e.target.value));
                setPage(0);
              }}
              className="h-7 rounded border border-line-strong bg-surface px-1 text-ink"
            >
              {PAGE_SIZES.map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </label>
          <Button onClick={() => setPage((p) => Math.max(0, p - 1))} disabled={page === 0}>
            Previous
          </Button>
          <Button onClick={() => setPage((p) => Math.min(lastPage, p + 1))} disabled={page >= lastPage}>
            Next
          </Button>
        </span>
      </div>
      <ScrollArea label="Data preview, scrollable" className="max-h-[560px] overflow-auto rounded-md border border-line" aria-busy={preview.isFetching}>
        <table className="data-table text-[12px]" aria-label="Data preview">
          <thead>
            {table.getHeaderGroups().map((group) => (
              <tr key={group.id}>
                <th scope="col" className="r text-ink-3">
                  #
                </th>
                {group.headers.map((header, i) => (
                  <th key={header.id} scope="col" className={NUMERIC.has(types[i] ?? "") ? "r" : ""}>
                    {header.isPlaceholder ? null : <table.FlexRender header={header} />}
                  </th>
                ))}
              </tr>
            ))}
          </thead>
          <tbody>
            {table.getRowModel().rows.map((row, r) => (
              <tr key={row.id}>
                <td className="num r text-ink-3">{page * pageSize + r + 1}</td>
                {row.getAllCells().map((cell, i) => (
                  <td key={cell.id} className={`num whitespace-nowrap ${NUMERIC.has(types[i] ?? "") ? "r" : ""}`}>
                    <table.FlexRender cell={cell} />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </ScrollArea>
    </div>
  );
}
