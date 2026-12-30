// Backend-for-frontend proxy: browser -> (same origin) -> this handler -> local API.
// Adds the server-held service token; enforces host/origin/CSRF policy; streams bodies.
import type { NextRequest } from "next/server";

import {
  CLIENT_IP_HEADER,
  CSRF_HEADER,
  FORWARD_REQUEST_HEADERS,
  FORWARD_RESPONSE_HEADERS,
  type ServerConfig,
  clientAddress,
  evaluateRequest,
  forwardedCookies,
  safeLocation,
  serverConfig,
  upstreamPath,
} from "@/server/policy";
import { apiBaseUrl, serviceToken } from "@/server/token";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

type Ctx = { params: Promise<{ path: string[] }> };

function errorJson(status: number, code: string, message: string): Response {
  return Response.json({ code, message, request_id: null, details: {} }, { status });
}

let server: ServerConfig | null = null;
function config(): ServerConfig {
  server ??= serverConfig(process.env);
  return server;
}

async function proxy(request: NextRequest, ctx: Ctx): Promise<Response> {
  const { path } = await ctx.params;
  const target = upstreamPath(path);
  const decision = evaluateRequest(
    {
      method: request.method,
      host: request.headers.get("host"),
      origin: request.headers.get("origin"),
      secFetchSite: request.headers.get("sec-fetch-site"),
      csrfHeader: request.headers.get(CSRF_HEADER),
      path: target,
    },
    config(),
  );
  if (!decision.ok) return errorJson(decision.status, decision.code, decision.message);
  if (!target) return errorJson(400, "invalid_path", "Invalid API path.");

  const url = new URL(target, apiBaseUrl());
  url.search = request.nextUrl.search;

  const headers = new Headers({ authorization: `Bearer ${serviceToken()}` });
  for (const name of FORWARD_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  if (config().publicUrl) {
    const cookies = forwardedCookies(request.headers.get("cookie"));
    if (cookies) headers.set("cookie", cookies);
    // ADR-019: per-client sign-in limits. Never forwarded from the browser (not in
    // FORWARD_REQUEST_HEADERS); derived from the trusted proxies' X-Forwarded-For only.
    const client = clientAddress(
      request.headers.get("x-forwarded-for"),
      config().trustedProxyHops ?? 0,
    );
    if (client) headers.set(CLIENT_IP_HEADER, client);
  }

  let upstream: Response;
  try {
    upstream = await fetch(url, {
      method: request.method,
      headers,
      body: request.method === "GET" ? undefined : request.body,
      // Required by Node's fetch to stream a request body.
      ...(request.method === "GET" ? {} : { duplex: "half" }),
      cache: "no-store",
      redirect: "manual",
    } as RequestInit);
  } catch {
    return errorJson(502, "api_unavailable", "The local Axiom API is not reachable.");
  }

  const out = new Headers({ "cache-control": "no-store" });
  for (const name of FORWARD_RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) out.set(name, value);
  }
  if (config().publicUrl) {
    for (const cookie of upstream.headers.getSetCookie()) out.append("set-cookie", cookie);
    const location = safeLocation(upstream.headers.get("location"), config());
    if (location) out.set("location", location);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export const GET = proxy;
export const POST = proxy;
