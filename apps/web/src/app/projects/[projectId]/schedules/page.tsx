"use client";

// Schedules: run a saved workflow revision or render a report on a timetable in a named time
// zone. The local scheduler runs inside the Axiom runner, so nothing fires while it is stopped;
// every scheduled time is recorded with what happened.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { useState } from "react";

import { PageHeader } from "@/components/shell";
import { Button, ErrorNotice, Loading, Panel, Tag } from "@/components/ui";
import { type Page, type ReportOut, type ScheduleOut, type SchedulePreview, type WorkflowOut, apiGet, apiPost } from "@/lib/api/client";
import { useProject } from "@/lib/api/hooks";
import { formatDateTime } from "@/lib/format";

const cls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const STATUS_TONE: Record<string, "accent" | "warn" | "neutral"> = { started: "accent", skipped_missed: "warn", skipped_overlap: "warn", failed_to_start: "warn" };
const STATUS_LABEL: Record<string, string> = { started: "started", skipped_missed: "missed (runner stopped)", skipped_overlap: "skipped (previous run still going)", failed_to_start: "could not start" };

export default function SchedulesPage() {
  const { projectId } = useParams<{ projectId: string }>();
  const qc = useQueryClient();
  const project = useProject(projectId);
  const schedules = useQuery({ queryKey: ["schedules", projectId], queryFn: ({ signal }) => apiGet<ScheduleOut[]>(`/projects/${projectId}/schedules`, { signal }), refetchInterval: 30_000 });
  const workflows = useQuery({ queryKey: ["workflows-for-schedules", projectId], queryFn: ({ signal }) => apiGet<Page<WorkflowOut>>(`/projects/${projectId}/workflows?limit=100`, { signal }) });
  const reports = useQuery({ queryKey: ["reports", projectId], queryFn: ({ signal }) => apiGet<ReportOut[]>(`/projects/${projectId}/reports`, { signal }) });
  const zones = useQuery({ queryKey: ["timezones"], queryFn: ({ signal }) => apiGet<string[]>("/timezones", { signal }), staleTime: Infinity });
  const [name, setName] = useState("");
  const [target, setTarget] = useState("");
  const [kind, setKind] = useState("daily");
  const [time, setTime] = useState("09:00");
  const [minute, setMinute] = useState("0");
  const [weekdays, setWeekdays] = useState<number[]>([0]);
  const [day, setDay] = useState("1");
  const [tz, setTz] = useState(() => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
  const [policy, setPolicy] = useState("skip");
  const [preview, setPreview] = useState<SchedulePreview[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  const targets = [
    ...(workflows.data?.items ?? []).filter((w) => w.latest_revision).map((w) => ({ value: `workflow_revision:${w.latest_revision?.id}`, label: `Run workflow “${w.name}” (revision ${w.latest_revision?.version_number})` })),
    ...(reports.data ?? []).map((r) => ({ value: `report:${r.id}`, label: `Render report “${r.title}”` })),
  ];
  const trigger = { kind, time, minute: Number(minute), weekdays, day_of_month: Number(day) };
  const act = async (fn: () => Promise<void>) => {
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e);
    }
  };
  const showPreview = () => act(async () => setPreview(await apiPost<SchedulePreview[]>("/schedule-previews", { trigger, timezone: tz, count: 5 })));
  const create = () =>
    act(async () => {
      const [target_kind, target_id] = target.split(":");
      await apiPost(`/projects/${projectId}/schedules`, { name, target_kind, target_id, trigger, timezone: tz, missed_policy: policy });
      setName("");
      setPreview(null);
      await qc.invalidateQueries({ queryKey: ["schedules", projectId] });
    });
  const toggle = (s: ScheduleOut) =>
    act(async () => {
      await apiPost(`/schedules/${s.id}/enabled`, { enabled: !s.enabled });
      await qc.invalidateQueries({ queryKey: ["schedules", projectId] });
    });

  return (
    <div className="space-y-4">
      <PageHeader title="Schedules" subtitle="Run saved workflows or render reports on a timetable in your time zone." crumbs={[{ href: `/projects/${projectId}`, label: project.data?.name ?? "Project" }]} />
      <p role="note" className="rounded border border-warn/40 bg-warn-soft p-2 text-[13px]">
        Schedules run only while the Axiom runner is running (for example during <code>corepack pnpm dev</code>). Times that pass while it is stopped are recorded as missed and handled by each schedule&apos;s missed-run policy.
      </p>
      {error != null && <ErrorNotice error={error} />}
      <div className="grid gap-4 xl:grid-cols-[400px_minmax(0,1fr)]">
        <Panel title="New schedule">
          <div className="space-y-2 text-[13px]">
            <input aria-label="Schedule name" placeholder="Name" className={cls} value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
            <select aria-label="What to run" className={cls} value={target} onChange={(e) => setTarget(e.target.value)}>
              <option value="">What should run…</option>
              {targets.map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
            <div className="grid grid-cols-2 gap-2">
              <select aria-label="Repeat" className={cls} value={kind} onChange={(e) => (setKind(e.target.value), setPreview(null))}>
                <option value="hourly">Every hour</option>
                <option value="daily">Every day</option>
                <option value="weekly">Every week</option>
                <option value="monthly">Every month</option>
              </select>
              {kind === "hourly" ? (
                <label className="flex items-center gap-1">
                  at minute
                  <input aria-label="Minute" type="number" min={0} max={59} className={cls} value={minute} onChange={(e) => setMinute(e.target.value)} />
                </label>
              ) : (
                <input aria-label="Time of day" type="time" className={cls} value={time} onChange={(e) => setTime(e.target.value)} />
              )}
            </div>
            {kind === "weekly" && (
              <fieldset className="flex flex-wrap gap-2">
                <legend className="sr-only">Weekdays</legend>
                {DAYS.map((d, i) => (
                  <label key={d} className="flex items-center gap-1 text-[12px]">
                    <input type="checkbox" checked={weekdays.includes(i)} onChange={(e) => setWeekdays(e.target.checked ? [...weekdays, i] : weekdays.filter((x) => x !== i))} />
                    {d}
                  </label>
                ))}
              </fieldset>
            )}
            {kind === "monthly" && (
              <label className="flex items-center gap-2">
                on day
                <input aria-label="Day of month" type="number" min={1} max={28} className={cls} value={day} onChange={(e) => setDay(e.target.value)} />
              </label>
            )}
            <select aria-label="Time zone" className={cls} value={tz} onChange={(e) => (setTz(e.target.value), setPreview(null))}>
              {(zones.data ?? [tz]).map((z) => (
                <option key={z}>{z}</option>
              ))}
            </select>
            <select aria-label="Missed-run policy" className={cls} value={policy} onChange={(e) => setPolicy(e.target.value)}>
              <option value="skip">If the runner was stopped: skip missed times (recorded)</option>
              <option value="run_latest">If the runner was stopped: run once for the latest missed time</option>
            </select>
            <div className="flex gap-2">
              <Button onClick={() => void showPreview()}>Preview</Button>
              <Button variant="primary" disabled={!name.trim() || !target} onClick={() => void create()}>
                Create schedule
              </Button>
            </div>
            {preview && (
              <ul aria-label="Next runs" className="text-[12px]">
                {preview.map((p) => (
                  <li key={p.utc}>
                    {p.local}
                    {p.note && <span className="text-warn"> — {p.note}</span>}
                  </li>
                ))}
              </ul>
            )}
            {targets.length === 0 && <p className="text-[12px] text-ink-3">Save a workflow revision or create a report first.</p>}
          </div>
        </Panel>
        <div className="space-y-4">
          {schedules.isLoading ? (
            <Loading />
          ) : (schedules.data ?? []).length === 0 ? (
            <Panel title="Schedules">
              <p className="text-[13px] text-ink-3">No schedules yet.</p>
            </Panel>
          ) : (
            (schedules.data ?? []).map((s) => (
              <Panel key={s.id} title={s.name} actions={<Button onClick={() => void toggle(s)}>{s.enabled ? "Pause" : "Resume"}</Button>}>
                <div className="space-y-2 text-[13px]">
                  <p className="flex flex-wrap items-center gap-2">
                    {s.enabled ? <Tag tone="accent">active</Tag> : <Tag>paused</Tag>}
                    <span>{s.target_label}</span>
                    <span className="text-ink-3">
                      {s.trigger.kind} · {s.timezone} · missed runs: {s.missed_policy === "skip" ? "skip" : "run latest"}
                    </span>
                  </p>
                  <p>
                    Next run: <strong>{s.enabled ? (s.next_run_local ?? "—") : "paused"}</strong>
                    {s.last_tick_at && <span className="text-ink-3"> · last checked {formatDateTime(s.last_tick_at)}</span>}
                  </p>
                  {(s.occurrences ?? []).length > 0 && (
                    <table className="w-full text-[12px]" aria-label={`History of ${s.name}`}>
                      <thead className="text-left text-ink-3">
                        <tr>
                          <th scope="col">scheduled (local)</th>
                          <th scope="col">outcome</th>
                          <th scope="col">note</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(s.occurrences ?? []).slice(0, 15).map((o) => (
                          <tr key={o.occurrence_key} className="border-t border-line">
                            <td className="py-0.5 pr-3">{o.occurrence_key.replace("T", " ")}</td>
                            <td className="pr-3">
                              <Tag tone={STATUS_TONE[o.status] ?? "neutral"}>{STATUS_LABEL[o.status] ?? o.status}</Tag>
                            </td>
                            <td className="text-ink-3">{o.note}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </Panel>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
