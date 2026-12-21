import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { type Page, expect, test as base } from "@playwright/test";
import type { AxeResults } from "axe-core";

const AXE = readFileSync(createRequire(import.meta.url).resolve("axe-core/axe.min.js"), "utf8");
const TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"];

/** Every axe violation on the current page, in both themes, as readable lines. */
export async function axeViolations(page: Page): Promise<string[]> {
  await page.evaluate(AXE);
  const original = await page.evaluate(() => document.documentElement.getAttribute("data-theme"));
  const lines: string[] = [];
  for (const theme of ["light", "dark"]) {
    const results = await page.evaluate(
      async ([name, tags]) => {
        document.documentElement.setAttribute("data-theme", name as string);
        // Let colour transitions finish: axe would otherwise measure a colour part-way through.
        await new Promise((done) => setTimeout(done, 350));
        const axe = (window as unknown as { axe: { run: (c: Document, o: object) => Promise<AxeResults> } }).axe;
        return axe.run(document, { runOnly: { type: "tag", values: tags as string[] }, resultTypes: ["violations"] });
      },
      [theme, TAGS] as const,
    );
    for (const v of results.violations) {
      for (const n of v.nodes) lines.push(`${theme} ${v.id} (${v.impact}): ${n.target.join(" ")} :: ${n.html.slice(0, 160)} :: ${(n.failureSummary ?? "").split("\n")[1]?.trim() ?? ""}`);
    }
  }
  await page.evaluate((t) => (t ? document.documentElement.setAttribute("data-theme", t) : document.documentElement.removeAttribute("data-theme")), original);
  return lines;
}

/** What makes the page scroll sideways at 200% zoom of a 1280 px wide window (empty: nothing). */
export async function sidewaysOverflow(page: Page): Promise<string[]> {
  const size = page.viewportSize();
  await page.setViewportSize({ width: 640, height: 512 });
  await page.waitForTimeout(300);
  const found = await page.evaluate(() => {
    const width = document.documentElement.clientWidth;
    if (document.documentElement.scrollWidth <= width) return [];
    const clipped = (el: Element) => {
      for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) if (getComputedStyle(p).overflowX !== "visible") return true;
      return false;
    };
    const wide = [...document.body.querySelectorAll("*")].filter((el) => el.getBoundingClientRect().right > width + 1 && !clipped(el));
    return wide.filter((el) => !wide.some((o) => o !== el && el.contains(o))).map((el) => `${Math.round(el.getBoundingClientRect().right - width)} px: ${el.outerHTML.slice(0, 180)}`);
  });
  if (size) await page.setViewportSize(size);
  return found;
}

/** Drop-in `test`: when a flow passes, the page it ended on (with real results) is scanned too. */
export const test = base.extend<{ axeAtEnd: undefined }>({
  axeAtEnd: [
    async ({ page }, use, info) => {
      await use(undefined);
      if (info.status !== info.expectedStatus || page.url() === "about:blank") return;
      expect.soft(await axeViolations(page), `accessibility of ${new URL(page.url()).pathname}`).toEqual([]);
      // The workflow canvas is a two-dimensional editor, which WCAG 1.4.10 exempts from reflow.
      if (!/\/workflows\/[^/]+$/.test(page.url())) expect.soft(await sidewaysOverflow(page), "sideways overflow at 200% zoom").toEqual([]);
    },
    { auto: true, timeout: 60_000 },
  ],
});

export { expect } from "@playwright/test";
export type { APIRequestContext, Page } from "@playwright/test";
