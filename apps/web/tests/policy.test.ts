import { describe, expect, it } from "vitest";

import { evaluateRequest, upstreamPath } from "@/server/policy";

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
