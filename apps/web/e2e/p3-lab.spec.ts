import { type APIRequestContext, expect, test } from "@playwright/test";

const BASE = "http://127.0.0.1:3012";
const H = { origin: BASE, "x-axiom-csrf": "1" };

// Student's sleep data (R `sleep`): Welch t = −1.8608, df = 17.776, p = 0.07939.
const SLEEP1 = [0.7, -1.6, -0.2, -1.2, -0.1, 3.4, 3.7, 0.8, 0.0, 2.0];
const SLEEP2 = [1.9, 0.8, 1.1, 0.1, -0.1, 4.4, 5.5, 1.6, 4.6, 3.4];
const CSV = ["extra,drug", ...SLEEP1.map((v) => `${v},A`), ...SLEEP2.map((v) => `${v},B`)].join("\n") + "\n";

/** The UI can be up before the API: wait for API health before calling it directly. */
async function waitForApi(req: APIRequestContext) {
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
}

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const r = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(r.ok(), await r.text()).toBeTruthy();
  return (await r.json()) as T;
}

async function importSleep(req: APIRequestContext, pid: string) {
  const up = await req.post(`/api/axiom/projects/${pid}/uploads`, {
    data: Buffer.from(CSV, "utf-8"),
    headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": "sleep.csv" },
  });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await api<{ id: string }>(req, `/projects/${pid}/datasets/import`, {
    upload_id: upload.id,
    dataset_name: "sleep",
    options: { format: "csv", dialect: upload.inspection.dialect, columns },
  });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 })
    .toBe("succeeded");
}

test("statistical lab: advisor → review → run → result → export → workflow", async ({ page }) => {
  const req = page.request;
  await waitForApi(req);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E lab ${Date.now()}` });
  await importSleep(req, project.id);

  await page.goto(`/projects/${project.id}/lab`);
  await expect(page.getByRole("heading", { name: "Statistical Lab", level: 1 })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByLabel("Dataset")).toHaveValue(/.+/, { timeout: 30_000 });

  await page.getByLabel("Goal").selectOption("compare_groups");
  await page.getByLabel("Outcome / variable").selectOption("extra");
  await page.getByLabel("Groups / second categorical variable").selectOption("drug");
  await page.getByRole("button", { name: "Recommend methods" }).click();

  const recs = page.getByRole("list", { name: "Recommendations" });
  await expect(recs.getByText("Welch's t-test")).toBeVisible();
  await expect(recs.getByText("recommended")).toBeVisible();
  // nothing has run yet: the advisor only recommends
  await expect(page.getByRole("region", { name: "Key results" })).toHaveCount(0);

  await page.getByRole("button", { name: "Review Welch's t-test" }).click();
  await expect(page.getByText("Review and run: Independent-samples t-test")).toBeVisible();
  await expect(page.getByText(/Observations are independent/).first()).toBeVisible(); // assumptions shown before running
  await page.getByRole("button", { name: "Run analysis" }).click();

  const key = page.getByRole("region", { name: "Key results" });
  await expect(key).toBeVisible({ timeout: 60_000 });
  await expect(key.getByText("Welch's t", { exact: true })).toBeVisible();
  await expect(key.getByText(/= -1\.861/)).toBeVisible();
  await expect(key.getByText(/p = 0\.0794/)).toBeVisible();
  await expect(page.getByLabel("Interpretation").getByText(/not evidence that H0 is true/)).toBeVisible();
  await expect(page.getByRole("region", { name: "Assumption checks" })).toBeVisible();
  await expect(page.getByRole("list", { name: "Analysis history" }).getByText(/Independent-samples t-test/)).toBeVisible();

  const html = page.getByRole("link", { name: "HTML report" });
  const href = await html.getAttribute("href");
  expect(href).toContain("format=html");
  const exported = await req.get(href ?? "");
  expect(exported.ok()).toBeTruthy();
  expect(await exported.text()).toContain("Welch");

  await page.getByRole("button", { name: "Create workflow" }).click();
  await expect(page).toHaveURL(/\/workflows\/[0-9a-f-]{36}$/, { timeout: 30_000 });
  await expect(page.locator('.react-flow__node[data-id="analysis"]')).toBeVisible({ timeout: 30_000 });
  await expect(page.locator('.react-flow__node[data-id="source"]')).toBeVisible();
});

test("power and sample size", async ({ page }) => {
  const req = page.request;
  await waitForApi(req);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E power ${Date.now()}` });
  await page.goto(`/projects/${project.id}/lab`);
  await expect(page.getByRole("heading", { name: "Statistical Lab", level: 1 })).toBeVisible({ timeout: 60_000 });
  await page.getByRole("tab", { name: "Power & sample size" }).click();
  await page.getByRole("button", { name: "Calculate" }).click();
  await expect(page.getByText("Required: 64 observations in group 1")).toBeVisible(); // G*Power: 64 per group
});
