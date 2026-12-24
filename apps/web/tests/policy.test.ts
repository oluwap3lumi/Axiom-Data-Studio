import { describe, expect, it } from "vitest";

import {
  evaluateRequest,
  forwardedCookies,
  safeLocation,
  serverConfig,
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
  });
  const pub = { ...base, host: "axiom.example.org" };

  it("needs a public URL and issuer, and is off by default", () => {
    expect(serverConfig({}).publicUrl).toBeNull();
    expect(() => serverConfig({ AXIOM_AUTH: "oidc" })).toThrow(/AXIOM_PUBLIC_URL/);
    expect(() => serverConfig({ AXIOM_AUTH: "oidc", AXIOM_PUBLIC_URL: "https://a.b" })).toThrow(
      /AXIOM_OIDC_ISSUER/,
    );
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
