"use client";

import { type ButtonHTMLAttributes, type HTMLAttributes, type KeyboardEvent, type ReactNode, useId, useRef } from "react";

import { ApiError } from "@/lib/api/client";

type Variant = "primary" | "secondary" | "ghost" | "danger";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-accent text-accent-ink hover:bg-accent-hover border-transparent",
  secondary: "bg-surface text-ink border-line-strong hover:bg-surface-2",
  ghost: "bg-transparent text-ink-2 border-transparent hover:bg-surface-2",
  danger: "bg-surface text-danger border-line-strong hover:bg-danger-soft",
};

export function Button({
  variant = "secondary",
  className = "",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant }) {
  return (
    <button
      type="button"
      {...props}
      className={`inline-flex h-8 items-center gap-1.5 whitespace-nowrap rounded-md border px-3 text-[13px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${VARIANTS[variant]} ${className}`}
    />
  );
}

export function Panel({
  title,
  actions,
  children,
  className = "",
  bodyClassName = "p-4",
}: {
  title?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  const headingId = useId();
  return (
    <section aria-labelledby={title ? headingId : undefined} className={`rounded-lg border border-line bg-surface ${className}`}>
      {(title || actions) && (
        <header className="flex min-h-11 flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-2">
          {title && (
            <h2 id={headingId} className="text-[13px] font-semibold tracking-wide text-ink">
              {title}
            </h2>
          )}
          {actions && <div className="flex items-center gap-2">{actions}</div>}
        </header>
      )}
      {/overflow-(x-)?auto/.test(bodyClassName) ? (
        <ScrollArea labelledBy={title ? headingId : undefined} className={bodyClassName}>
          {children}
        </ScrollArea>
      ) : (
        <div className={bodyClassName}>{children}</div>
      )}
    </section>
  );
}

/** A scrolling block of read-only content. It takes keyboard focus so arrow keys can scroll it. */
export function ScrollArea({
  as: Element = "div",
  label,
  labelledBy,
  ...props
}: HTMLAttributes<HTMLElement> & { as?: "div" | "pre"; label?: string; labelledBy?: string }) {
  return <Element role="group" tabIndex={0} aria-label={label} aria-labelledby={labelledBy} {...props} />;
}

const STATE_STYLE: Record<string, string> = {
  queued: "bg-surface-2 text-ink-2",
  running: "bg-accent-soft text-accent",
  succeeded: "bg-ok-soft text-ok",
  failed: "bg-danger-soft text-danger",
  cancelled: "bg-surface-2 text-ink-3",
  interrupted: "bg-warn-soft text-warn",
};

export function StateBadge({ state, extra }: { state: string; extra?: string }) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide ${STATE_STYLE[state] ?? "bg-surface-2 text-ink-2"}`}
    >
      {state === "running" && <span aria-hidden className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />}
      {state}
      {extra && <span className="font-normal normal-case">· {extra}</span>}
    </span>
  );
}

export function Tag({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "accent" | "warn" }) {
  const tones = {
    neutral: "border-line text-ink-2",
    accent: "border-accent/40 text-accent",
    warn: "border-warn/40 text-warn",
  };
  return <span className={`inline-flex items-center rounded border px-1.5 py-px text-[11px] font-medium ${tones[tone]}`}>{children}</span>;
}

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div role="status" className="flex items-center gap-2 p-4 text-ink-3">
      <span aria-hidden className="h-3 w-3 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
      {label}
    </div>
  );
}

export function ErrorNotice({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const api = error instanceof ApiError ? error : null;
  const message = api?.message ?? (error instanceof Error ? error.message : "Something went wrong.");
  return (
    <div role="alert" className="flex items-start justify-between gap-3 rounded-md border border-danger/40 bg-danger-soft p-3 text-[13px]">
      <div>
        <p className="font-semibold text-danger">{message}</p>
        {api && (
          <p className="mt-0.5 font-mono text-[11px] text-ink-2">
            {api.code}
            {api.requestId ? ` · request ${api.requestId}` : ""}
          </p>
        )}
      </div>
      {onRetry && (
        <Button onClick={onRetry} variant="secondary">
          Retry
        </Button>
      )}
    </div>
  );
}

export function Notices({ items }: { items: { code: string; message: string; column?: string | null }[] }) {
  if (!items.length) return null;
  return (
    <ul className="space-y-1.5" aria-label="Warnings">
      {items.map((w, i) => (
        <li key={`${w.code}-${i}`} className="rounded-md border border-warn/40 bg-warn-soft px-3 py-2 text-[13px] text-ink">
          <span className="font-semibold text-warn">{w.column ? `${w.column}: ` : ""}</span>
          {w.message}
          <span className="ml-2 font-mono text-[11px] text-ink-3">{w.code}</span>
        </li>
      ))}
    </ul>
  );
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="flex flex-col items-center justify-center gap-2 px-6 py-12 text-center">
      <p className="text-[15px] font-semibold text-ink">{title}</p>
      {children && <div className="max-w-md text-ink-3">{children}</div>}
    </div>
  );
}

export function Stat({ label, value, hint }: { label: string; value: ReactNode; hint?: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[11px] font-semibold uppercase tracking-wider text-ink-3">{label}</dt>
      <dd className="num mt-0.5 truncate text-[15px] font-semibold text-ink">{value}</dd>
      {hint && <dd className="text-[11px] text-ink-3">{hint}</dd>}
    </div>
  );
}

/** Accessible tabs (WAI-ARIA tabs pattern, arrow-key navigation). */
export function Tabs<T extends string>({
  tabs,
  active,
  onChange,
  label,
}: {
  tabs: { id: T; label: ReactNode }[];
  active: T;
  onChange: (id: T) => void;
  label: string;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const base = useId();
  const onKey = (e: KeyboardEvent, idx: number) => {
    const dir = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    if (!dir) return;
    e.preventDefault();
    const next = (idx + dir + tabs.length) % tabs.length;
    const tab = tabs[next];
    if (tab) {
      onChange(tab.id);
      refs.current[next]?.focus();
    }
  };
  return (
    <div role="tablist" aria-label={label} className="flex flex-wrap gap-1 border-b border-line">
      {tabs.map((t, i) => {
        const selected = t.id === active;
        return (
          <button
            key={t.id}
            ref={(el) => {
              refs.current[i] = el;
            }}
            id={`${base}-${t.id}`}
            role="tab"
            type="button"
            aria-selected={selected}
            tabIndex={selected ? 0 : -1}
            onClick={() => onChange(t.id)}
            onKeyDown={(e) => onKey(e, i)}
            className={`-mb-px border-b-2 px-3 py-2 text-[13px] font-medium ${selected ? "border-accent text-ink" : "border-transparent text-ink-3 hover:text-ink"}`}
          >
            {t.label}
          </button>
        );
      })}
    </div>
  );
}
