import { describe, expect, it } from "vitest";

import { segments, toCodePoints } from "@/lib/codepoints";

const TEXT = "Kind staff 😀 but the wait\r\nwas long";

describe("code-point offsets", () => {
  it("counts an emoji as one character", () => {
    expect(toCodePoints(TEXT, TEXT.indexOf("but"))).toBe(TEXT.indexOf("but") - 1);
    expect(toCodePoints(TEXT, TEXT.length)).toBe([...TEXT].length);
    expect(toCodePoints(TEXT, 0)).toBe(0);
  });

  it("splits overlapping spans without changing the text", () => {
    const at = (q: string) => toCodePoints(TEXT, TEXT.indexOf(q));
    const a = { id: "a", start: at("but"), end: at("but") + "but the wait".length };
    const b = { id: "b", start: at("the"), end: at("the") + "the wait\r\nwas".length };
    const s = segments(TEXT, [a, b]);
    expect(s.map((x) => x.text).join("")).toBe(TEXT);
    expect(s.map((x) => [x.text, x.spans])).toEqual([
      ["Kind staff 😀 ", []],
      ["but ", ["a"]],
      ["the wait", ["a", "b"]],
      ["\r\nwas", ["b"]],
      [" long", []],
    ]);
  });

  it("handles text without spans and spans at the edges", () => {
    expect(segments("abc", [])).toEqual([{ text: "abc", spans: [] }]);
    expect(segments("abc", [{ id: "x", start: 0, end: 3 }])).toEqual([{ text: "abc", spans: ["x"] }]);
  });
});
