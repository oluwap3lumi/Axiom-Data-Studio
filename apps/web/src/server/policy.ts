// Pure request-policy logic for the BFF proxy (unit-tested; no Next.js imports).
//
// Threat model (local mode): a malicious website open in the same browser must not be able
// to drive the local API (CSRF), read responses, or reach it via DNS rebinding. The service
// token never leaves the server.

export const LOOPBACK_HOSTNAMES = new Set(["127.0.0.1", "localhost", "[::1]"]);
export const CSRF_HEADER = "x-axiom-csrf";
export const ALLOWED_METHODS = new Set(["GET", "POST"]);

// Request headers forwarded upstream (everything else is dropped, incl. cookies).
export const FORWARD_REQUEST_HEADERS = ["content-type", "x-axiom-filename", "accept"];
// Response headers forwarded back to the browser.
export const FORWARD_RESPONSE_HEADERS = [
  "content-type",
  "content-disposition",
  "content-length",
  "x-request-id",
  "x-content-digest",
  "retry-after",
];

const SEGMENT = /^[A-Za-z0-9-]{1,64}$/;

export type PolicyDecision = { ok: true } | { ok: false; status: number; code: string; message: string };

const deny = (status: number, code: string, message: string): PolicyDecision => ({
  ok: false,
  status,
  code,
  message,
});

/** Validate and join proxied path segments. Returns null for anything suspicious. */
export function upstreamPath(segments: readonly string[]): string | null {
  if (segments.length === 0 || segments.length > 8) return null;
  for (const s of segments) {
    if (!SEGMENT.test(s)) return null;
  }
  return "/api/v1/" + segments.join("/");
}

function hostnameOf(hostHeader: string | null): string | null {
  if (!hostHeader) return null;
  try {
    return new URL(`http://${hostHeader}`).hostname;
  } catch {
    return null;
  }
}

export interface RequestFacts {
  method: string;
  host: string | null;
  origin: string | null;
  secFetchSite: string | null;
  csrfHeader: string | null;
}

/**
 * Host must be loopback (DNS-rebinding defence). Mutations additionally require a
 * same-origin Origin header, no cross-site Fetch Metadata, and a custom header that
 * cross-origin pages cannot send without a (never granted) CORS preflight.
 */
export function evaluateRequest(f: RequestFacts): PolicyDecision {
  if (!ALLOWED_METHODS.has(f.method)) return deny(405, "method_not_allowed", "Method not allowed.");
  const hostname = hostnameOf(f.host);
  if (!hostname || !LOOPBACK_HOSTNAMES.has(hostname)) {
    return deny(403, "forbidden_host", "Requests must target the local loopback address.");
  }
  if (f.secFetchSite && !["same-origin", "none"].includes(f.secFetchSite)) {
    return deny(403, "cross_site_request", "Cross-site requests are not allowed.");
  }
  if (f.method !== "GET") {
    if (!f.origin) return deny(403, "origin_required", "A same-origin Origin header is required.");
    let originHost: string;
    try {
      originHost = new URL(f.origin).host;
    } catch {
      return deny(403, "origin_mismatch", "Origin is not valid.");
    }
    if (originHost !== f.host) return deny(403, "origin_mismatch", "Origin does not match host.");
    if (f.csrfHeader !== "1") return deny(403, "csrf_header_missing", "Missing CSRF header.");
  }
  return { ok: true };
}
