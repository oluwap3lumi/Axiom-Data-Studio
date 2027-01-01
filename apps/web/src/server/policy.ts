// Pure request-policy logic for the BFF proxy (unit-tested; no Next.js imports).
//
// Threat model (local mode): a malicious website open in the same browser must not be able
// to drive the local API (CSRF), read responses, or reach it via DNS rebinding. The service
// token never leaves the server.
//
// Server mode (AXIOM_AUTH=oidc): the same checks against the configured public address
// instead of loopback. People sign in through the API's OIDC flow; the BFF forwards only
// Axiom's own session and sign-in cookies upstream and passes Set-Cookie/Location back.
// See docs/security/multi-user-threat-model.md.

import { isIP } from "node:net";

export const LOOPBACK_HOSTNAMES = new Set(["127.0.0.1", "localhost", "[::1]"]);
export const CSRF_HEADER = "x-axiom-csrf";
export const ALLOWED_METHODS = new Set(["GET", "POST"]);

// Request headers forwarded upstream (everything else is dropped; cookies: see below).
// x-request-id / traceparent: the proxy's request id for log correlation (ADR-027); the API
// accepts only 32 hex digits and never trusts them for anything else.
export const FORWARD_REQUEST_HEADERS = [
  "content-type",
  "x-axiom-filename",
  "accept",
  "x-request-id",
  "traceparent",
];
// Response headers forwarded back to the browser.
export const FORWARD_RESPONSE_HEADERS = [
  "content-type",
  "content-disposition",
  "content-length",
  "x-request-id",
  "x-content-digest",
  "retry-after",
];

// Server mode: the only cookies forwarded to the API (all other cookies are dropped).
export const FORWARD_COOKIES = new Set(["axiom_session", "__Host-axiom_session", "axiom_login"]);
// The provider sends the browser back here with a cross-site top-level GET.
export const CROSS_SITE_GET_PATHS = new Set(["/api/v1/auth/callback"]);

// ADR-019: the client address sent to the API (which accepts it only with the service token).
export const CLIENT_IP_HEADER = "x-axiom-client-ip";

// ADR-021: API paths the BFF never proxies. Metrics are for the monitoring network only.
export const BLOCKED_UPSTREAM = new Set(["metrics"]);

const LOOPBACK_URL_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);
const HSTS_MAX = 63_072_000; // two years
const HSTS_PRELOAD_MIN = 31_536_000; // the preload list's minimum: one year

export interface ServerConfig {
  /** Public origin, e.g. https://axiom.example.org; null in local mode. */
  publicUrl: URL | null;
  /** The identity provider's issuer URL: the only off-site redirect the BFF passes on. */
  issuer?: URL | null;
  /** Reverse proxies in front of this server that append to X-Forwarded-For (0 = none). */
  trustedProxyHops?: number;
  /** ADR-021: the public URL is https, so every request must have arrived over https. */
  requireHttps?: boolean;
  /** Strict-Transport-Security value for https responses; null = not sent. */
  hsts?: string | null;
}

/**
 * ADR-021: an absolute https URL (an origin only, if `origin`). http is accepted only for a
 * loopback host and only with AXIOM_ALLOW_LOOPBACK_HTTP=1 (testing on one computer).
 */
export function httpsUrl(name: string, raw: string, loopbackHttp: boolean, origin = false): URL {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new Error(`${name} is not a valid URL`);
  }
  if (!url.hostname || url.username || url.password) {
    throw new Error(`${name} must be an absolute URL with a host and no credentials`);
  }
  if (url.search || url.hash || raw.includes("#") || raw.includes("?")) {
    throw new Error(`${name} must not contain a query or a fragment`);
  }
  if (origin && url.pathname !== "/") {
    throw new Error(`${name} must be an origin only, e.g. https://axiom.example.org`);
  }
  if (url.protocol === "https:") return url;
  if (url.protocol === "http:" && LOOPBACK_URL_HOSTS.has(url.hostname)) {
    if (loopbackHttp) return url;
    throw new Error(`${name} must use https; http on this computer needs AXIOM_ALLOW_LOOPBACK_HTTP=1 (testing only)`);
  }
  throw new Error(`${name} must use https`);
}

function wholeNumber(name: string, raw: string, max: number): number {
  if (!/^\d+$/.test(raw) || Number(raw) > max) {
    throw new Error(`${name} must be a whole number from 0 to ${max}`);
  }
  return Number(raw);
}

/** The Strict-Transport-Security value from AXIOM_HSTS_* (ADR-021); null when max-age is 0. */
export function hstsValue(env: Record<string, string | undefined>): string | null {
  const maxAge = wholeNumber("AXIOM_HSTS_MAX_AGE", env.AXIOM_HSTS_MAX_AGE ?? "31536000", HSTS_MAX);
  const flag = (name: string): boolean => {
    const v = env[name] ?? "0";
    if (v !== "0" && v !== "1") throw new Error(`${name} must be 0 or 1`);
    return v === "1";
  };
  const sub = flag("AXIOM_HSTS_INCLUDE_SUBDOMAINS");
  const preload = flag("AXIOM_HSTS_PRELOAD");
  if (preload && (!sub || maxAge < HSTS_PRELOAD_MIN)) {
    throw new Error(
      "AXIOM_HSTS_PRELOAD=1 needs AXIOM_HSTS_INCLUDE_SUBDOMAINS=1 and AXIOM_HSTS_MAX_AGE of at least 31536000",
    );
  }
  if (maxAge === 0) return null;
  return `max-age=${maxAge}${sub ? "; includeSubDomains" : ""}${preload ? "; preload" : ""}`;
}

/** Read server-mode settings from the environment (null publicUrl = local mode). */
export function serverConfig(env: Record<string, string | undefined>): ServerConfig {
  if ((env.AXIOM_AUTH ?? "local") !== "oidc") return { publicUrl: null };
  const raw = env.AXIOM_PUBLIC_URL;
  if (!raw) throw new Error("AXIOM_PUBLIC_URL is required when AXIOM_AUTH=oidc");
  const issuer = env.AXIOM_OIDC_ISSUER;
  if (!issuer) throw new Error("AXIOM_OIDC_ISSUER is required when AXIOM_AUTH=oidc");
  const loopbackHttp = (env.AXIOM_ALLOW_LOOPBACK_HTTP ?? "") === "1";
  const publicUrl = httpsUrl("AXIOM_PUBLIC_URL", raw.replace(/\/+$/, ""), loopbackHttp, true);
  const issuerUrl = httpsUrl("AXIOM_OIDC_ISSUER", issuer, loopbackHttp);
  const hops = wholeNumber("AXIOM_TRUSTED_PROXY_HOPS", env.AXIOM_TRUSTED_PROXY_HOPS ?? "0", 10);
  const requireHttps = publicUrl.protocol === "https:";
  // This server does not terminate TLS, so an https address means a proxy in front of it; only
  // a trusted proxy's X-Forwarded-Proto can say a request arrived over https (fail closed).
  if (requireHttps && hops < 1) {
    throw new Error(
      "An https AXIOM_PUBLIC_URL needs AXIOM_TRUSTED_PROXY_HOPS of at least 1 (the TLS proxy in front of this server)",
    );
  }
  return {
    publicUrl,
    issuer: issuerUrl,
    trustedProxyHops: hops,
    requireHttps,
    hsts: requireHttps ? hstsValue(env) : null,
  };
}

/** The scheme the trusted proxy reported, or null if absent, repeated or not http(s). */
export function forwardedProto(header: string | null): "https" | "http" | null {
  if (!header) return null;
  const v = header.trim().toLowerCase();
  return v === "https" || v === "http" ? v : null;
}

export type TransportDecision =
  | { action: "next" }
  | { action: "redirect"; location: string }
  | { action: "deny"; status: number; code: string; message: string };

/**
 * ADR-021, for every request in server mode: arrive over https (as the trusted proxy reports
 * in X-Forwarded-Proto) at the public host. GET and HEAD are redirected to the canonical
 * https address; anything else is refused, so a request body is never sent twice or in clear.
 * The redirect target is built from AXIOM_PUBLIC_URL only, never from request headers.
 */
export function transportDecision(
  f: { method: string; host: string | null; forwardedProto: string | null; pathname: string; search: string },
  server: ServerConfig,
): TransportDecision {
  if (!server.publicUrl || !server.requireHttps) return { action: "next" };
  const https = forwardedProto(f.forwardedProto) === "https";
  const hostOk = (f.host ?? "").toLowerCase() === server.publicUrl.host.toLowerCase();
  if (https && hostOk) return { action: "next" };
  if (f.method === "GET" || f.method === "HEAD") {
    // Set as components, never parsed as a URL, so "//evil" or "/\\evil" cannot change the host.
    const target = new URL(server.publicUrl.origin);
    target.pathname = f.pathname.startsWith("/") ? f.pathname : "/";
    target.search = f.search;
    return { action: "redirect", location: target.toString() };
  }
  return https
    ? { action: "deny", status: 403, code: "forbidden_host", message: "Requests must target this site's public address." }
    : { action: "deny", status: 403, code: "https_required", message: "Use the site's https address." };
}

/**
 * The client's address from X-Forwarded-For, counting `hops` trusted proxies from the right
 * (each appends the address it received the request from). Entries further left can be
 * written by the client and are never used. Null when it cannot be determined.
 */
export function clientAddress(forwardedFor: string | null, hops: number): string | null {
  if (hops < 1 || !forwardedFor || forwardedFor.length > 4096) return null;
  const entries = forwardedFor
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
  if (entries.length < hops) return null;
  const candidate = entries[entries.length - hops] ?? "";
  return isIP(candidate) ? candidate : null;
}

/** Keep only Axiom's own cookies from a Cookie header; null if none remain. */
export function forwardedCookies(header: string | null): string | null {
  if (!header) return null;
  const kept = header
    .split(";")
    .map((part) => part.trim())
    .filter((part) => FORWARD_COOKIES.has(part.split("=", 1)[0] ?? ""));
  return kept.length ? kept.join("; ") : null;
}

/** Same-origin redirect targets only: an absolute path, never another site. */
export function safeLocation(location: string | null, server: ServerConfig): string | null {
  if (!location) return null;
  if (location.startsWith("/") && !location.startsWith("//") && !location.startsWith("/\\")) {
    return location;
  }
  // The sign-in redirect to the identity provider is the one absolute URL allowed.
  if (server.publicUrl && server.issuer) {
    try {
      const u = new URL(location);
      if (u.origin === server.issuer.origin) return u.toString();
    } catch {
      return null;
    }
  }
  return null;
}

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
  if (BLOCKED_UPSTREAM.has((segments[0] ?? "").toLowerCase())) return null;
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
  /** Upstream path (/api/v1/...), for the one cross-site GET that is allowed. */
  path?: string | null;
}

/**
 * Host must be loopback in local mode, or the public host in server mode (DNS-rebinding
 * defence). Mutations additionally require a same-origin Origin header, no cross-site Fetch
 * Metadata, and a custom header that cross-origin pages cannot send without a (never
 * granted) CORS preflight.
 */
export function evaluateRequest(f: RequestFacts, server: ServerConfig = { publicUrl: null }): PolicyDecision {
  if (!ALLOWED_METHODS.has(f.method)) return deny(405, "method_not_allowed", "Method not allowed.");
  const hostname = hostnameOf(f.host);
  if (server.publicUrl) {
    if (!f.host || f.host.toLowerCase() !== server.publicUrl.host.toLowerCase()) {
      return deny(403, "forbidden_host", "Requests must target this site's public address.");
    }
  } else if (!hostname || !LOOPBACK_HOSTNAMES.has(hostname)) {
    return deny(403, "forbidden_host", "Requests must target the local loopback address.");
  }
  const crossSiteOk = f.method === "GET" && server.publicUrl !== null && CROSS_SITE_GET_PATHS.has(f.path ?? "");
  if (f.secFetchSite && !["same-origin", "none"].includes(f.secFetchSite) && !crossSiteOk) {
    return deny(403, "cross_site_request", "Cross-site requests are not allowed.");
  }
  if (f.method !== "GET") {
    if (!f.origin) return deny(403, "origin_required", "A same-origin Origin header is required.");
    let originHost: string;
    try {
      const o = new URL(f.origin);
      if (server.publicUrl && o.protocol !== server.publicUrl.protocol) {
        return deny(403, "origin_mismatch", "Origin does not match this site.");
      }
      originHost = o.host;
    } catch {
      return deny(403, "origin_mismatch", "Origin is not valid.");
    }
    if (originHost !== f.host) return deny(403, "origin_mismatch", "Origin does not match host.");
    if (f.csrfHeader !== "1") return deny(403, "csrf_header_missing", "Missing CSRF header.");
  }
  return { ok: true };
}
