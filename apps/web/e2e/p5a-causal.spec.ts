import { type APIRequestContext, type Page, expect, test } from "@playwright/test";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };

// Seeded synthetic confounded data: z → treated, z → y, treated → y with true effect 2.
function rng(seed: number) {
  return () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const r = rng(42);
const normal = () => Math.sqrt(-2 * Math.log(r() + 1e-12)) * Math.cos(2 * Math.PI * r());
const ROWS = Array.from({ length: 3000 }, () => {
  const z = normal();
  const treated = r() < 1 / (1 + Math.exp(-z));
  const y = 2 * (treated ? 1 : 0) + 1.5 * z + normal();
  return `${z.toFixed(5)},${treated ? "yes" : "no"},${y.toFixed(5)}`;
});
const CSV = ["z,treated,y", ...ROWS].join("\n") + "\n";

async function waitForApi(req: APIRequestContext) {
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
}

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

async function importCsv(req: APIRequestContext, pid: string) {
  const up = await req.post(`/api/axiom/projects/${pid}/uploads`, {
    data: Buffer.from(CSV, "utf-8"),
    headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": "obs.csv" },
  });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await api<{ id: string }>(req, `/projects/${pid}/datasets/import`, { upload_id: upload.id, dataset_name: "observational", options: { format: "csv", dialect: upload.inspection.dialect, columns } });
  await expect.poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 }).toBe("succeeded");
}

async function arrow(page: Page, from: string, to: string) {
  await page.getByLabel("Edge cause").selectOption(from);
  await page.getByLabel("Edge effect").selectOption(to);
  await page.getByRole("button", { name: "Add arrow" }).click();
}

async function confirmAll(page: Page) {
  const boxes = page.getByRole("group", { name: "Assumptions" }).getByRole("checkbox");
  for (let i = 0; i < (await boxes.count()); i++) await boxes.nth(i).check();
}

test("causal: author graph → confirm assumptions → identify → estimate; latent confounder → not identified", async ({ page }) => {
  test.setTimeout(240_000);
  const req = page.request;
  await waitForApi(req);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E causal ${Date.now()}` });
  await importCsv(req, project.id);

  await page.goto(`/projects/${project.id}/causal`);
  await expect(page.getByRole("heading", { name: "Causal analysis", level: 1 })).toBeVisible({ timeout: 60_000 });
  for (const c of ["z", "treated", "y"]) await page.getByRole("checkbox", { name: c, exact: true }).check();
  await arrow(page, "z", "treated");
  await arrow(page, "z", "y");
  await arrow(page, "treated", "y");
  await expect(page.getByRole("img", { name: /z causes treated; z causes y; treated causes y/ })).toBeVisible();
  await page.getByLabel("Treatment", { exact: true }).selectOption("treated");
  await page.getByLabel("Outcome", { exact: true }).selectOption("y");
  // yes/no was imported as a boolean column: the values are pre-filled as true/false.
  await expect(page.getByLabel("Treated value")).toHaveValue("true");
  await expect(page.getByLabel("Control value")).toHaveValue("false");

  const review = page.getByRole("button", { name: "Review" });
  await expect(review).toBeDisabled(); // nothing runs until every assumption is confirmed
  await confirmAll(page);
  await review.click();
  await expect(page.getByLabel("Causal configuration")).toContainText('"confirmed_assumptions"');
  await page.getByRole("button", { name: "Identify and estimate" }).click();

  const estimates = page.getByRole("region", { name: "Key results" });
  await expect(estimates).toBeVisible({ timeout: 120_000 });
  const text = (await estimates.innerText()).replace(/\s+/g, " ");
  const m = text.match(/ATE\s*=?\s*(-?\d+\.\d+)/);
  expect(m, text).not.toBeNull();
  expect(Math.abs(Number(m?.[1]) - 2)).toBeLessThan(0.2);
  await expect(page.getByText("not proven by the data")).toBeVisible();

  // Add an unobserved confounder of treatment and outcome: no back-door set exists.
  await page.getByLabel("Latent variable name").fill("U");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await arrow(page, "U", "treated");
  await arrow(page, "U", "y");
  await confirmAll(page);
  await page.getByRole("button", { name: "Review" }).click();
  await page.getByRole("button", { name: "Identify and estimate" }).click();
  await expect(page.getByText("not identified", { exact: true }).first()).toBeVisible({ timeout: 120_000 });
  await expect(page.getByText("treated ← U → y").first()).toBeVisible();
});
