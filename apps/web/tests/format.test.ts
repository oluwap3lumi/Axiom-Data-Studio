import { describe, expect, it } from "vitest";

import { UNDEFINED_MARK, formatBytes, formatNumber, formatRate, shortDigest } from "@/lib/format";

describe("formatNumber", () => {
  it("keeps undefined visible, never zero", () => {
    expect(formatNumber(null)).toBe(UNDEFINED_MARK);
    expect(formatNumber(undefined)).toBe(UNDEFINED_MARK);
  });
  it("passes exact string values through unchanged", () => {
    expect(formatNumber("12345678901234567890.12")).toBe("12345678901234567890.12");
    expect(formatNumber("NaN")).toBe("NaN");
  });
  it("formats integers exactly and floats to significant digits", () => {
    expect(formatNumber(1234567)).toBe("1,234,567");
    expect(formatNumber(113.10714285714286)).toBe("113.107");
    expect(formatNumber(0.00001234)).toBe("1.23400e-5");
    expect(formatNumber(0)).toBe("0");
  });
});

describe("formatRate", () => {
  it("formats a rate and keeps an undefined rate undefined", () => {
    expect(formatRate(0.125)).toBe("12.5%");
    expect(formatRate(null)).toBe(UNDEFINED_MARK);
  });
});

describe("misc", () => {
  it("formats bytes and digests", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KiB");
    expect(shortDigest("sha256:abcdef0123456789abcd")).toBe("sha256:abcdef012345…");
  });
});
