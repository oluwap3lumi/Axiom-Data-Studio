// Backend-for-frontend proxy: browser -> (same origin) -> this handler -> local API.
// Adds the server-held service token; enforces host/origin/CSRF policy; streams bodies.
import type { NextRequest } from "next/server";

import {
  CSRF_HEADER,
  FORWARD_REQUEST_HEADERS,
  FORWARD_RESPONSE_HEADERS,
  evaluateRequest,
  upstreamPath,
} from "@/server/policy";
import { apiBaseUrl, serviceToken } from "@/server/token";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

type Ctx = { params: Promise<{ path: string[] }> };

function errorJson(status: number, code: string, message: string): Response {
  return Response.json({ code, message, request_id: null, details: {} }, { status });
}

async function proxy(request: NextRequest, ctx: Ctx): Promise<Response> {
  const decision = evaluateRequest({
    method: request.method,
    host: request.headers.get("host"),
    origin: request.headers.get("origin"),
    secFetchSite: request.headers.get("sec-fetch-site"),
    csrfHeader: request.headers.get(CSRF_HEADER),
  });
  if (!decision.ok) return errorJson(decision.status, decision.code, decision.message);

  const { path } = await ctx.params;
  const target = upstreamPath(path);
  if (!target) return errorJson(400, "invalid_path", "Invalid API path.");

  const url = new URL(target, apiBaseUrl());
  url.search = request.nextUrl.search;

  const headers = new Headers({ authorization: `Bearer ${serviceToken()}` });
  for (const name of FORWARD_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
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
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export const GET = proxy;
export const POST = proxy;
