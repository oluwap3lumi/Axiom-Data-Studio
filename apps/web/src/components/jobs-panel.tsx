"use client";

import { Button, ErrorNotice, Panel, StateBadge } from "@/components/ui";
import { TERMINAL_JOB_STATES } from "@/lib/api/client";
import { useJobAction, useProjectJobs } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

const KIND_LABEL: Record<string, string> = {
  "dataset.import": "Import",
  "dataset.profile": "Profile",
  "dataset.quality": "Quality checks",
};

/** Run/log panel: actual job states from the durable queue, with cancel/retry. */
export function JobsPanel({ projectId }: { projectId: string }) {
  const jobs = useProjectJobs(projectId);
  const action = useJobAction(projectId);
  return (
    <Panel title="Recent runs" bodyClassName="overflow-x-auto">
      {jobs.error && (
        <div className="p-3">
          <ErrorNotice error={jobs.error} onRetry={() => jobs.refetch()} />
        </div>
      )}
      {action.error && (
        <div className="p-3">
          <ErrorNotice error={action.error} />
        </div>
      )}
      {jobs.data && jobs.data.items.length === 0 && <p className="p-4 text-ink-3">No runs yet.</p>}
      {jobs.data && jobs.data.items.length > 0 && (
        <table className="data-table" aria-label="Recent runs">
          <thead>
            <tr>
              <th scope="col">Kind</th>
              <th scope="col">State</th>
              <th scope="col">Created</th>
              <th scope="col">Detail</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {jobs.data.items.map((j) => (
              <tr key={j.id}>
                <td>
                  {KIND_LABEL[j.kind] ?? j.kind}
                  {j.attempt > 1 && <span className="ml-1 text-[11px] text-ink-3">attempt {j.attempt}</span>}
                </td>
                <td>
                  <StateBadge state={j.state} extra={j.cancel_requested && j.state === "running" ? "cancelling" : undefined} />
                </td>
                <td className="num whitespace-nowrap text-ink-3">{formatDateTime(j.created_at)}</td>
                <td className="max-w-xs truncate text-[12px] text-ink-2" title={j.error_message ?? undefined}>
                  {j.error_message ?? (typeof j.result?.row_count === "number" ? `${j.result.row_count.toLocaleString()} rows` : "")}
                </td>
                <td className="whitespace-nowrap text-right">
                  {!TERMINAL_JOB_STATES.has(j.state) && (
                    <Button variant="ghost" onClick={() => action.mutate({ jobId: j.id, action: "cancel" })} disabled={j.cancel_requested}>
                      Cancel
                    </Button>
                  )}
                  {["failed", "cancelled", "interrupted"].includes(j.state) && (
                    <Button variant="ghost" onClick={() => action.mutate({ jobId: j.id, action: "retry" })}>
                      Retry
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Panel>
  );
}
