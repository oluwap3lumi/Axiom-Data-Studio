import type { QualCode } from "@/lib/api/client";

/** "Parent / Child" display path of a code. */
export function codePath(codes: QualCode[], id: string): string {
  const byId = new Map(codes.map((c) => [c.id, c]));
  const parts: string[] = [];
  let cur = byId.get(id);
  while (cur && parts.length < 10) {
    parts.unshift(cur.name);
    cur = cur.parent_id ? byId.get(cur.parent_id) : undefined;
  }
  return parts.join(" / ") || id;
}

/** New stable code id; kept across renames and moves. */
export function newCodeId(): string {
  return crypto.randomUUID().replaceAll("-", "").slice(0, 12);
}
