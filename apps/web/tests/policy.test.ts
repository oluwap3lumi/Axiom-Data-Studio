import { describe, expect, it } from "vitest";

import {
  FORWARD_REQUEST_HEADERS,
  clientAddress,
  evaluateRequest,
  forwardedCookies,
  safeLocation,
  serverConfig,
  BLOCKED_UPSTREAM,
  forwardedProto,
  hstsValue,
  transportDecision,
  upstreamPath,
} from "@/server/policy";

const base = {
  method: "GET",
  host: "127.0.0.1:3000",
  origin: null,
  secFetchSite: null,
  csrfHeader: null,
};

describe("upstreamPath", () => {
  it("joins safe segments under /api/v1", () => {
    expect(upstreamPath(["projects", "0f8fad5b-d9cb-469f-a165-70867728950e"])).toBe(
      "/api/v1/projects/0f8fad5b-d9cb-469f-a165-70867728950e",
    );
  });
  it.each([[[]], [[".."]], [["projects", "..", "x"]], [["a%2F..%2F"]], [["a/b"]], [["x".repeat(65)]]])(
    "rejects %j",
    (segments) => {
      expect(upstreamPath(segments)).toBeNull();
    },
  );
});

describe("evaluateRequest", () => {
  it("allows same-origin GET on loopback", () => {
    expect(evaluateRequest(base)).toEqual({ ok: true });
  });
  it("rejects non-loopback hosts (DNS rebinding)", () => {
    const r = evaluateRequest({ ...base, host: "attacker.example:3000" });
    expect(r.ok).toBe(false);
  });
  it("rejects cross-site fetch metadata", () => {
    expect(evaluateRequest({ ...base, secFetchSite: "cross-site" }).ok).toBe(false);
  });
  it("requires origin + CSRF header for POST", () => {
    const post = { ...base, method: "POST" };
    expect(evaluateRequest(post).ok).toBe(false);
    expect(evaluateRequest({ ...post, origin: "http://127.0.0.1:3000" }).ok).toBe(false);
    expect(evaluateRequest({ ...post, origin: "http://evil.example", csrfHeader: "1" }).ok).toBe(false);
    expect(evaluateRequest({ ...post, origin: "http://localhost:3000", csrfHeader: "1" }).ok).toBe(false);
    expect(evaluateRequest({ ...post, origin: "http://127.0.0.1:3000", csrfHeader: "1" })).toEqual({ ok: true });
  });
  it("rejects other methods", () => {
    expect(evaluateRequest({ ...base, method: "DELETE" }).ok).toBe(false);
  });
});

describe("server mode", () => {
  const server = serverConfig({
    AXIOM_AUTH: "oidc",
    AXIOM_PUBLIC_URL: "https://axiom.example.org",
    AXIOM_OIDC_ISSUER: "https://idp.example.org/realms/axiom",
    AXIOM_TRUSTED_PROXY_HOPS: "1",
  });
  const pub = { ...base, host: "axiom.example.org" };

  it("needs a public URL and issuer, and is off by default", () => {
    expect(serverConfig({}).publicUrl).toBeNull();
    expect(() => serverConfig({ AXIOM_AUTH: "oidc" })).toThrow(/AXIOM_PUBLIC_URL/);
    expect(() => serverConfig({ AXIOM_AUTH: "oidc", AXIOM_PUBLIC_URL: "https://a.b" })).toThrow(
      /AXIOM_OIDC_ISSUER/,
    );
    expect(server.requireHttps).toBe(true);
  });
  it("accepts only the public host", () => {
    expect(evaluateRequest(pub, server)).toEqual({ ok: true });
    expect(evaluateRequest(base, server).ok).toBe(false);
    expect(evaluateRequest({ ...pub, host: "evil.example" }, server).ok).toBe(false);
  });
  it("allows the cross-site sign-in callback GET and nothing else cross-site", () => {
    const cb = { ...pub, secFetchSite: "cross-site", path: "/api/v1/auth/callback" };
    expect(evaluateRequest(cb, server)).toEqual({ ok: true });
    expect(evaluateRequest({ ...cb, method: "POST" }, server).ok).toBe(false);
    expect(evaluateRequest({ ...cb, path: "/api/v1/projects" }, server).ok).toBe(false);
    expect(evaluateRequest(cb).ok).toBe(false); // not in local mode
  });
  it("checks the origin scheme for mutations", () => {
    const post = { ...pub, method: "POST", csrfHeader: "1" };
    expect(evaluateRequest({ ...post, origin: "https://axiom.example.org" }, server)).toEqual({ ok: true });
    expect(evaluateRequest({ ...post, origin: "http://axiom.example.org" }, server).ok).toBe(false);
    expect(evaluateRequest({ ...post, origin: "https://evil.example" }, server).ok).toBe(false);
  });
  it("forwards only Axiom's own cookies", () => {
    expect(forwardedCookies("a=1; axiom_session=s; _ga=x; axiom_login=l")).toBe(
      "axiom_session=s; axiom_login=l",
    );
    expect(forwardedCookies("__Host-axiom_session=s")).toBe("__Host-axiom_session=s");
    expect(forwardedCookies("other=1")).toBeNull();
    expect(forwardedCookies(null)).toBeNull();
  });
  it("passes on same-site paths and the provider's address only", () => {
    expect(safeLocation("/projects", server)).toBe("/projects");
    expect(safeLocation("//evil.example", server)).toBeNull();
    expect(safeLocation("/\\evil.example", server)).toBeNull();
    expect(safeLocation("https://idp.example.org/realms/axiom/auth?x=1", server)).toBe(
      "https://idp.example.org/realms/axiom/auth?x=1",
    );
    expect(safeLocation("https://evil.example/", server)).toBeNull();
    expect(safeLocation("https://idp.example.org/", { publicUrl: null })).toBeNull();
  });
});

describe("client address for rate limits (ADR-019)", () => {
  it("takes the entry added by the outermost trusted proxy", () => {
    expect(clientAddress("203.0.113.7", 1)).toBe("203.0.113.7");
    expect(clientAddress("198.51.100.1, 203.0.113.7", 1)).toBe("203.0.113.7");
    expect(clientAddress("198.51.100.1, 203.0.113.7, 10.0.0.2", 2)).toBe("203.0.113.7");
    expect(clientAddress("2001:db8::1", 1)).toBe("2001:db8::1");
  });

  it("ignores entries a client could write and anything that is not an address", () => {
    // A client sends "X-Forwarded-For: 1.2.3.4"; the proxy appends the real address.
    expect(clientAddress("1.2.3.4, 203.0.113.7", 1)).toBe("203.0.113.7");
    expect(clientAddress("203.0.113.7", 2)).toBeNull(); // fewer entries than trusted hops
    expect(clientAddress("not-an-ip", 1)).toBeNull();
    expect(clientAddress("203.0.113.7", 0)).toBeNull(); // no trusted proxy configured
    expect(clientAddress(null, 1)).toBeNull();
    expect(clientAddress("1.1.1.1,".repeat(1000), 1)).toBeNull(); // oversized header
  });

  it("is never forwarded from the browser", () => {
    expect(FORWARD_REQUEST_HEADERS).not.toContain("x-axiom-client-ip");
    expect(FORWARD_REQUEST_HEADERS).not.toContain("x-forwarded-for");
  });

  it("reads and validates AXIOM_TRUSTED_PROXY_HOPS", () => {
    const env = {
      AXIOM_AUTH: "oidc",
      AXIOM_PUBLIC_URL: "https://axiom.example.org",
      AXIOM_OIDC_ISSUER: "https://idp.example.org",
    };
    // ADR-021: an https address means a TLS proxy in front, which must be trusted.
    expect(() => serverConfig(env)).toThrow(/AXIOM_TRUSTED_PROXY_HOPS of at least 1/);
    expect(serverConfig({ ...env, AXIOM_TRUSTED_PROXY_HOPS: "1" }).trustedProxyHops).toBe(1);
    expect(() => serverConfig({ ...env, AXIOM_TRUSTED_PROXY_HOPS: "11" })).toThrow();
    expect(() => serverConfig({ ...env, AXIOM_TRUSTED_PROXY_HOPS: "-1" })).toThrow();
    expect(() => serverConfig({ ...env, AXIOM_TRUSTED_PROXY_HOPS: "one" })).toThrow();
  });
});

describe("HTTPS and proxy trust (ADR-021)", () => {
  const env = {
    AXIOM_AUTH: "oidc",
    AXIOM_PUBLIC_URL: "https://axiom.example.org",
    AXIOM_OIDC_ISSUER: "https://idp.example.org/realms/axiom",
    AXIOM_TRUSTED_PROXY_HOPS: "1",
  };
  const server = serverConfig(env);
  const get = { method: "GET", host: "axiom.example.org", forwardedProto: "https", pathname: "/projects", search: "?a=1" };

  it("requires an https origin for the public URL", () => {
    const bad: Array<[string, RegExp]> = [
      ["http://axiom.example.org", /must use https/],
      ["http://127.0.0.1:3000", /AXIOM_ALLOW_LOOPBACK_HTTP/],
      ["ftp://axiom.example.org", /must use https/],
      ["axiom.example.org", /not a valid URL/],
      ["https://user:pw@axiom.example.org", /no credentials/],
      ["https://axiom.example.org/axiom", /origin only/],
      ["https://axiom.example.org/?x=1", /query or a fragment/],
      ["https://axiom.example.org#x", /query or a fragment/],
      ["https://axiom.example.org:99999", /not a valid URL/],
    ];
    for (const [url, message] of bad) {
      expect(() => serverConfig({ ...env, AXIOM_PUBLIC_URL: url }), url).toThrow(message);
    }
    expect(() => serverConfig({ ...env, AXIOM_OIDC_ISSUER: "http://idp.example.org" })).toThrow(/https/);
    expect(serverConfig({ ...env, AXIOM_PUBLIC_URL: "https://axiom.example.org/" }).publicUrl?.origin).toBe(
      "https://axiom.example.org",
    );
  });

  it("accepts loopback http only with the explicit test switch, and never elsewhere", () => {
    const local = { ...env, AXIOM_PUBLIC_URL: "http://127.0.0.1:3000", AXIOM_OIDC_ISSUER: "http://127.0.0.1:8180/r" };
    expect(() => serverConfig(local)).toThrow(/AXIOM_ALLOW_LOOPBACK_HTTP/);
    const ok = serverConfig({ ...local, AXIOM_ALLOW_LOOPBACK_HTTP: "1", AXIOM_TRUSTED_PROXY_HOPS: "0" });
    expect(ok.requireHttps).toBe(false);
    expect(ok.hsts).toBeNull();
    expect(() =>
      serverConfig({ ...env, AXIOM_PUBLIC_URL: "http://axiom.example.org", AXIOM_ALLOW_LOOPBACK_HTTP: "1" }),
    ).toThrow(/must use https/);
    expect(() => serverConfig({ ...local, AXIOM_ALLOW_LOOPBACK_HTTP: "true" })).toThrow(/AXIOM_ALLOW_LOOPBACK_HTTP/);
  });

  it("passes https requests to the public host", () => {
    expect(transportDecision(get, server)).toEqual({ action: "next" });
    expect(transportDecision({ ...get, forwardedProto: " HTTPS " }, server)).toEqual({ action: "next" });
  });

  it("redirects plain http GET and HEAD to the canonical https address", () => {
    for (const forwarded of ["http", null, "https, http", "https,https", "wss"]) {
      expect(transportDecision({ ...get, forwardedProto: forwarded }, server), String(forwarded)).toEqual({
        action: "redirect",
        location: "https://axiom.example.org/projects?a=1",
      });
    }
    expect(transportDecision({ ...get, method: "HEAD", forwardedProto: "http" }, server).action).toBe("redirect");
  });

  it("refuses http mutations instead of redirecting them", () => {
    expect(transportDecision({ ...get, method: "POST", forwardedProto: "http" }, server)).toMatchObject({
      action: "deny",
      status: 403,
      code: "https_required",
    });
  });

  it("never redirects to a host taken from the request", () => {
    // A spoofed Host header: redirected to the configured public address, not to evil.example.
    expect(transportDecision({ ...get, host: "evil.example" }, server)).toEqual({
      action: "redirect",
      location: "https://axiom.example.org/projects?a=1",
    });
    for (const pathname of ["//evil.example/x", "/\\evil.example/x", "evil.example"]) {
      const d = transportDecision({ ...get, forwardedProto: "http", pathname, search: "" }, server);
      expect(d.action).toBe("redirect");
      if (d.action === "redirect") expect(new URL(d.location).host, pathname).toBe("axiom.example.org");
    }
    expect(transportDecision({ ...get, method: "POST", host: "evil.example" }, server)).toMatchObject({
      action: "deny",
      code: "forbidden_host",
    });
  });

  it("does nothing in local mode or with the loopback test switch", () => {
    expect(transportDecision({ ...get, forwardedProto: null }, { publicUrl: null })).toEqual({ action: "next" });
  });

  it("reads the forwarded scheme strictly", () => {
    expect(forwardedProto("https")).toBe("https");
    expect(forwardedProto("http")).toBe("http");
    expect(forwardedProto("https, http")).toBeNull(); // appended by a second proxy: ambiguous
    expect(forwardedProto(null)).toBeNull();
  });

  it("builds HSTS conservatively", () => {
    expect(server.hsts).toBe("max-age=31536000");
    expect(hstsValue({ AXIOM_HSTS_MAX_AGE: "300" })).toBe("max-age=300");
    expect(hstsValue({ AXIOM_HSTS_MAX_AGE: "0" })).toBeNull();
    expect(hstsValue({ AXIOM_HSTS_INCLUDE_SUBDOMAINS: "1" })).toBe("max-age=31536000; includeSubDomains");
    expect(hstsValue({ AXIOM_HSTS_INCLUDE_SUBDOMAINS: "1", AXIOM_HSTS_PRELOAD: "1" })).toBe(
      "max-age=31536000; includeSubDomains; preload",
    );
    expect(() => hstsValue({ AXIOM_HSTS_PRELOAD: "1" })).toThrow(/INCLUDE_SUBDOMAINS/);
    expect(() =>
      hstsValue({ AXIOM_HSTS_PRELOAD: "1", AXIOM_HSTS_INCLUDE_SUBDOMAINS: "1", AXIOM_HSTS_MAX_AGE: "300" }),
    ).toThrow(/31536000/);
    expect(() => hstsValue({ AXIOM_HSTS_MAX_AGE: "-1" })).toThrow();
    expect(() => hstsValue({ AXIOM_HSTS_MAX_AGE: "99999999999" })).toThrow();
    expect(() => hstsValue({ AXIOM_HSTS_INCLUDE_SUBDOMAINS: "yes" })).toThrow();
  });

  it("never proxies the metrics endpoint", () => {
    expect(BLOCKED_UPSTREAM.has("metrics")).toBe(true);
    expect(upstreamPath(["metrics"])).toBeNull();
    expect(upstreamPath(["Metrics"])).toBeNull();
    expect(upstreamPath(["projects", "metrics"])).toBe("/api/v1/projects/metrics");
  });
});
