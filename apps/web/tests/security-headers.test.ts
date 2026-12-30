// ADR-021: the web server's own security headers (also sent behind the TLS proxy).
import { afterEach, describe, expect, it, vi } from "vitest";

async function headersFor(nodeEnv: string): Promise<Map<string, string>> {
  vi.resetModules();
  vi.stubEnv("NODE_ENV", nodeEnv);
  const { default: config } = await import("../next.config");
  const rules = (await config.headers?.()) ?? [];
  const all = rules.find((r) => r.source === "/:path*");
  return new Map((all?.headers ?? []).map((h) => [h.key.toLowerCase(), h.value]));
}

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("security headers", () => {
  it("sends the fixed headers on every path", async () => {
    const h = await headersFor("production");
    expect(h.get("x-content-type-options")).toBe("nosniff");
    expect(h.get("x-frame-options")).toBe("DENY");
    expect(h.get("referrer-policy")).toBe("no-referrer");
    expect(h.get("permissions-policy")).toContain("camera=()");
  });

  it("has a production CSP without eval, framing, plugins or third-party origins", async () => {
    const csp = (await headersFor("production")).get("content-security-policy") ?? "";
    const directives = new Map(
      csp.split(";").map((d) => {
        const [name, ...values] = d.trim().split(/\s+/);
        return [name ?? "", values];
      }),
    );
    expect(directives.get("default-src")).toEqual(["'self'"]);
    expect(directives.get("frame-ancestors")).toEqual(["'none'"]);
    expect(directives.get("connect-src")).toEqual(["'self'"]);
    expect(directives.get("form-action")).toEqual(["'self'"]);
    expect(directives.get("base-uri")).toEqual(["'self'"]);
    expect(csp).not.toContain("unsafe-eval");
    expect(csp).not.toMatch(/https?:|\*/); // no other origins, no wildcards
  });

  it("does not send HSTS itself (the proxy hook adds it only to https requests)", async () => {
    expect((await headersFor("production")).has("strict-transport-security")).toBe(false);
  });
});
