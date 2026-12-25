import { type APIRequestContext, axeViolations, expect, sidewaysOverflow, test } from "./axe";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
const CSV = ["region,units,price", ...Array.from({ length: 40 }, (_, i) => `${i % 2 ? "south" : "north"},${10 + (i % 7)},${(5 + (i % 5) / 2).toFixed(2)}`)].join("\n") + "\n";
const SECTIONS = ["", "/sql", "/workflows", "/lab", "/models", "/causal", "/mechanistic", "/qualitative", "/decisions", "/reports", "/schedules", "/connections", "/copilot"];

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

/** One project with one imported dataset; returns the routes that exist for it. */
async function seed(req: APIRequestContext): Promise<string[]> {
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E accessibility ${Date.now()}` });
  const up = await req.post(`/api/axiom/projects/${project.id}/uploads`, {
    data: Buffer.from(CSV, "utf-8"),
    headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": "sales.csv" },
  });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await api<{ id: string }>(req, `/projects/${project.id}/datasets/import`, {
    upload_id: upload.id,
    dataset_name: "sales",
    options: { format: "csv", dialect: upload.inspection.dialect, columns },
  });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 60_000 })
    .toBe("succeeded");
  return ["/projects", ...SECTIONS.map((s) => `/projects/${project.id}${s}`)];
}

test("every page: no axe violations in light and dark, and one h1 and one main landmark", async ({ page }) => {
  test.setTimeout(300_000);
  for (const path of await seed(page.request)) {
    await page.goto(path);
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1, { timeout: 60_000 });
    await expect(page.getByRole("main")).toHaveCount(1);
    await page.waitForLoadState("networkidle");
    expect.soft(await axeViolations(page), path.replace(/\/projects\/[^/]+/, "/projects/:id")).toEqual([]);
  }
});

test("keyboard: skip link comes first and works, and focus is always visible", async ({ page }) => {
  const [, project = ""] = await seed(page.request);
  await page.goto(project);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeFocused();
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeInViewport();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/#main$/);
  await page.keyboard.press("Tab");
  expect(await page.evaluate(() => document.querySelector("main")?.contains(document.activeElement))).toBe(true);

  await page.goto(project);
  await page.waitForLoadState("networkidle");
  for (let i = 0; i < 25; i++) {
    await page.keyboard.press("Tab");
    const state = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement;
      if (el === document.body) return "end";
      const s = getComputedStyle(el);
      return (s.outlineStyle !== "none" && parseFloat(s.outlineWidth) > 0) || s.boxShadow !== "none" ? "ok" : el.outerHTML.slice(0, 160);
    });
    if (state === "end") break;
    expect.soft(state, `focus indicator at Tab stop ${i + 1}`).toBe("ok");
  }
});

test("reflow: at 200% zoom of a 1280 px window no page scrolls sideways", async ({ page }) => {
  test.setTimeout(180_000);
  for (const path of await seed(page.request)) {
    await page.goto(path);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible({ timeout: 60_000 });
    await page.waitForLoadState("networkidle");
    expect.soft(await sidewaysOverflow(page), path.replace(/\/projects\/[^/]+/, "/projects/:id")).toEqual([]);
  }
});
