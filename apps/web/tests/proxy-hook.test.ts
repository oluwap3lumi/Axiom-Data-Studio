// ADR-021: the Next.js proxy hook (src/proxy.ts) applies the transport policy to real requests.
import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

const SERVER_ENV = {
  AXIOM_AUTH: "oidc",
  AXIOM_PUBLIC_URL: "https://axiom.example.org",
  AXIOM_OIDC_ISSUER: "https://idp.example.org/realms/axiom",
  AXIOM_TRUSTED_PROXY_HOPS: "1",
};

async function hook(env: Record<string, string>) {
  vi.resetModules();
  for (const [k, v] of Object.entries(env)) vi.stubEnv(k, v);
  return (await import("@/proxy")).proxy;
}

function request(url: string, headers: Record<string, string>, method = "GET"): NextRequest {
  return new NextRequest(url, { method, headers });
}

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("proxy hook", () => {
  it("passes https requests to the public host and adds HSTS", async () => {
    const proxy = await hook(SERVER_ENV);
    const r = proxy(
      request("http://127.0.0.1:3000/projects", { host: "axiom.example.org", "x-forwarded-proto": "https" }),
    );
    expect(r.headers.get("x-middleware-next")).toBe("1");
    expect(r.headers.get("strict-transport-security")).toBe("max-age=31536000");
  });

  it("redirects a request that did not arrive over https", async () => {
    const proxy = await hook(SERVER_ENV);
    const r = proxy(request("http://127.0.0.1:3000/projects?x=1", { host: "axiom.example.org" }));
    expect(r.status).toBe(308);
    expect(r.headers.get("location")).toBe("https://axiom.example.org/projects?x=1");
  });

  it("refuses a plain-http mutation", async () => {
    const proxy = await hook(SERVER_ENV);
    const r = proxy(
      request("http://127.0.0.1:3000/api/axiom/projects", { host: "axiom.example.org", "x-forwarded-proto": "http" }, "POST"),
    );
    expect(r.status).toBe(403);
    expect((await r.json()).code).toBe("https_required");
  });

  it("fails every request when the configuration is unsafe", async () => {
    const proxy = await hook({ ...SERVER_ENV, AXIOM_PUBLIC_URL: "http://axiom.example.org" });
    expect(() => proxy(request("http://127.0.0.1:3000/", { host: "axiom.example.org" }))).toThrow(/https/);
  });

  it("changes nothing in local mode", async () => {
    const proxy = await hook({ AXIOM_AUTH: "local" });
    const r = proxy(request("http://127.0.0.1:3000/", { host: "127.0.0.1:3000" }));
    expect(r.headers.get("x-middleware-next")).toBe("1");
    expect(r.headers.get("strict-transport-security")).toBeNull();
  });
});
