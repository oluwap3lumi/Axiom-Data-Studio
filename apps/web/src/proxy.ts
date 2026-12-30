// ADR-021: transport policy for every request in server mode (Next.js 16 "proxy", formerly
// middleware; runs on Node.js). Requests must have arrived over https at the public host, as
// reported by the trusted TLS proxy in front of this server; GET/HEAD are redirected to the
// canonical https address, anything else is refused. https responses carry HSTS. Local mode
// (loopback, no sign-in) is unchanged. The decisions are in src/server/policy.ts (unit-tested).
import { type NextRequest, NextResponse } from "next/server";

import { type ServerConfig, serverConfig, transportDecision } from "@/server/policy";

let server: ServerConfig | null = null;
function config(): ServerConfig {
  // Throws on an unsafe configuration: every request then fails instead of falling back to http.
  server ??= serverConfig(process.env);
  return server;
}

export function proxy(request: NextRequest): NextResponse {
  const cfg = config();
  const decision = transportDecision(
    {
      method: request.method,
      host: request.headers.get("host"),
      forwardedProto: request.headers.get("x-forwarded-proto"),
      pathname: request.nextUrl.pathname,
      search: request.nextUrl.search,
    },
    cfg,
  );
  if (decision.action === "redirect") {
    return NextResponse.redirect(decision.location, 308);
  }
  if (decision.action === "deny") {
    return NextResponse.json(
      { code: decision.code, message: decision.message, request_id: null, details: {} },
      { status: decision.status },
    );
  }
  const response = NextResponse.next();
  if (cfg.hsts) response.headers.set("strict-transport-security", cfg.hsts);
  return response;
}
