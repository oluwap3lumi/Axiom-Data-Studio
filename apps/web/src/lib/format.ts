// Display formatting. Formatting never changes stored values; undefined stays visibly undefined.

export const UNDEFINED_MARK = "—";

/** Numbers with up to `digits` significant digits; integers shown exactly with grouping. */
export function formatNumber(value: number | string | null | undefined, digits = 6): string {
  if (value === null || value === undefined) return UNDEFINED_MARK;
  if (typeof value === "string") return value; // exact decimals / big ints / NaN markers
  if (!Number.isFinite(value)) return String(value);
  if (Number.isInteger(value)) return value.toLocaleString("en-US");
  const abs = Math.abs(value);
  if (abs !== 0 && (abs < 1e-4 || abs >= 1e12)) return value.toExponential(digits - 1);
  return Number(value.toPrecision(digits)).toLocaleString("en-US", { maximumFractionDigits: 12 });
}

export function formatCount(n: number): string {
  return n.toLocaleString("en-US");
}

/** Rate in [0,1] as a percentage; null (undefined denominator) is shown as undefined. */
export function formatRate(rate: number | null | undefined, digits = 1): string {
  if (rate === null || rate === undefined) return UNDEFINED_MARK;
  return `${(rate * 100).toFixed(digits)}%`;
}

export function formatBytes(n: number): string {
  const units = ["B", "KiB", "MiB", "GiB"];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return i === 0 ? `${v} B` : `${v.toFixed(1)} ${units[i]}`;
}

export function formatDateTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function shortDigest(digest: string): string {
  const [algo, hex] = digest.split(":");
  return hex ? `${algo}:${hex.slice(0, 12)}…` : digest;
}

export function cellText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "boolean") return value ? "true" : "false";
  return String(value);
}
