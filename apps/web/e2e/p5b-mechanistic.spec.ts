import { type APIRequestContext, expect, test } from "@playwright/test";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
// Decay towards 10 % with k = 0.15/day from 100 %, small deterministic noise.
const ROWS = Array.from({ length: 40 }, (_, i) => {
  const noise = (((i * 37) % 11) - 5) / 20;
  return `${i},${(10 + 90 * Math.exp(-0.15 * i) + noise).toFixed(4)}`;
});
const CSV = ["day,condition", ...ROWS].join("\n") + "\n";

async function waitForApi(req: APIRequestContext) {
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
}

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

test("mechanistic: simulate vs analytic → unit error refused → calibrate with holdout", async ({ page }) => {
  test.setTimeout(240_000);
  const req = page.request;
  await waitForApi(req);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E mech ${Date.now()}` });
  const up = await req.post(`/api/axiom/projects/${project.id}/uploads`, { data: Buffer.from(CSV, "utf-8"), headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": "asset.csv" } });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_name === "day" ? "integer" : "float" }));
  const job = await api<{ id: string }>(req, `/projects/${project.id}/datasets/import`, { upload_id: upload.id, dataset_name: "asset", options: { format: "csv", dialect: upload.inspection.dialect, columns } });
  await expect.poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 }).toBe("succeeded");

  await page.goto(`/projects/${project.id}/mechanistic`);
  await expect(page.getByRole("heading", { name: "Mechanistic lab", level: 1 })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByRole("list", { name: "Equations" })).toContainText("dX/dt = −k · (X − X∞)");
  await page.getByLabel("State unit").fill("%");
  await page.getByLabel("k value").fill("0.15");
  await expect(page.getByLabel("k unit")).toHaveValue("1/day");
  await page.getByLabel("x_inf value").fill("10");
  await page.getByRole("button", { name: "Simulate" }).click();
  await expect(page.getByText("Maximum difference from the analytic solution")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("img", { name: /Simulated trajectory/ })).toBeVisible();

  await page.getByLabel("k unit").fill("kg");
  await page.getByRole("button", { name: "Simulate" }).click();
  await expect(page.getByText(/'k' has unit 'kg', but its dimension is 1\/<time>/)).toBeVisible();
  await page.getByLabel("k unit").fill("1/day");

  await page.getByRole("tab", { name: "Calibrate to data" }).click();
  await page.getByLabel("State unit").fill("%");
  await page.getByLabel("k value").fill("0.05");
  await expect(page.getByLabel("fit k")).toBeChecked();
  await page.getByLabel("fit x_inf").check(); // the floor is unknown: estimate it too
  await page.getByLabel("Time column").selectOption("day");
  await page.getByLabel("Observed state").selectOption("condition");
  await page.getByRole("button", { name: "Review" }).click();
  await expect(page.getByLabel("Calibration configuration")).toContainText('"holdout_fraction": 0.2');
  await page.getByRole("button", { name: "Calibrate" }).click();

  const key = page.getByRole("region", { name: "Key results" });
  await expect(key).toBeVisible({ timeout: 120_000 });
  const text = (await key.innerText()).replace(/\s+/g, " ");
  const m = text.match(/k \(empirical estimate\)\s*=\s*(\d+\.\d+)/);
  expect(m, text).not.toBeNull();
  expect(Math.abs(Number(m?.[1]) - 0.15)).toBeLessThan(0.02);
  await expect(page.getByRole("img", { name: "Observed values and calibrated model trajectory" })).toBeVisible();
  await expect(page.getByText("These equations are structural assumptions, not findings.")).toBeVisible();
});
