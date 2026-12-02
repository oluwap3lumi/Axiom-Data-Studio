import { type APIRequestContext, expect, test } from "@playwright/test";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };

// Deterministic synthetic data: y = 3 + 2x − (south ? 1 : 0) + small periodic noise.
const ROWS = Array.from({ length: 200 }, (_, i) => {
  const x = ((i * 37) % 101) / 10 - 5;
  const region = i % 2 ? "south" : "north";
  const noise = (((i * 53) % 17) - 8) / 40;
  return `${x.toFixed(2)},${region},${(3 + 2 * x - (region === "south" ? 1 : 0) + noise).toFixed(4)}`;
});
const CSV = ["x,region,y", ...ROWS].join("\n") + "\n";

async function waitForApi(req: APIRequestContext) {
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
}

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const r = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(r.ok(), await r.text()).toBeTruthy();
  return (await r.json()) as T;
}

async function importCsv(req: APIRequestContext, pid: string, name: string, csv: string) {
  const up = await req.post(`/api/axiom/projects/${pid}/uploads`, {
    data: Buffer.from(csv, "utf-8"),
    headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": `${name}.csv` },
  });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await api<{ id: string }>(req, `/projects/${pid}/datasets/import`, {
    upload_id: upload.id,
    dataset_name: name,
    options: { format: "csv", dialect: upload.inspection.dialect, columns },
  });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 })
    .toBe("succeeded");
}

test("models: configure → review → train → held-out evaluation → model card → score", async ({ page }) => {
  test.setTimeout(240_000);
  const req = page.request;
  await waitForApi(req);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E models ${Date.now()}` });
  await importCsv(req, project.id, "demand", CSV);

  await page.goto(`/projects/${project.id}/models`);
  await expect(page.getByRole("heading", { name: "Models", level: 1 })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByLabel("Dataset", { exact: true })).toHaveValue(/.+/, { timeout: 30_000 });
  await page.getByLabel("Task").selectOption("regression");
  await page.getByLabel("Model name").fill("Demand E2E");
  await page.getByLabel("Target").selectOption("y");
  await page.getByRole("checkbox", { name: /^x float/ }).check();
  await page.getByRole("checkbox", { name: /^region string/ }).check();
  await page.getByRole("button", { name: "Review configuration" }).click();

  // The exact configuration is shown before anything runs.
  const cfg = page.getByLabel("Training configuration");
  await expect(cfg).toContainText('"target": "y"');
  await expect(cfg).toContainText('"strategy": "random"');
  await expect(page.getByText("Training job")).toHaveCount(0);
  await page.getByRole("button", { name: "Train", exact: true }).click();

  const candidates = page.getByRole("table", { name: "Candidate models" });
  await expect(candidates).toBeVisible({ timeout: 180_000 });
  await expect(candidates.getByText("Baseline: training mean")).toBeVisible();
  await expect(candidates.getByRole("row", { name: /Linear regression \(OLS\) selected/ })).toBeVisible();
  await expect(page.getByText(/the test rows played no part in selection/)).toBeVisible();
  await expect(page.getByRole("img", { name: "Held-out actual versus predicted values" })).toBeVisible();
  await expect(page.getByText("holdout separation")).toBeVisible();

  const card = await page.getByRole("link", { name: "Model card (.md)" }).getAttribute("href");
  const md = await req.get(card ?? "");
  expect(md.ok()).toBeTruthy();
  expect(await md.text()).toContain("# Model card: Demand E2E");

  // Score new data, with an unseen category reported.
  await importCsv(req, project.id, "new_rows", "id,x,region\n1,0.5,north\n2,1.0,east\n");
  await page.reload();
  await page.getByRole("button", { name: /Demand E2E/ }).click();
  await page.getByLabel("Dataset to score").selectOption({ label: "new_rows" });
  await page.getByRole("checkbox", { name: "id", exact: true }).check();
  await page.getByRole("button", { name: "Score" }).click();
  const runs = page.getByRole("table", { name: "Prediction runs" });
  await expect(runs).toBeVisible({ timeout: 120_000 });
  await expect(runs.getByText("region: 1")).toBeVisible();
});
