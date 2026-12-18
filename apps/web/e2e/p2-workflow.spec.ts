import { type APIRequestContext, type Page, expect, test } from "@playwright/test";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";

const FIX = resolve(import.meta.dirname, "../../../tests/fixtures");
const BASE = "http://127.0.0.1:3012";
const H = { origin: BASE, "x-axiom-csrf": "1" };

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const r = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(r.ok(), await r.text()).toBeTruthy();
  return (await r.json()) as T;
}

async function importCsv(req: APIRequestContext, pid: string, file: string, name: string, decimals: string[] = []) {
  const up = await req.post(`/api/axiom/projects/${pid}/uploads`, {
    data: readFileSync(join(FIX, file)),
    headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": file },
  });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) =>
    decimals.includes(c.suggested_name)
      ? { source_index: c.index, name: c.suggested_name, logical_type: "decimal", precision: 12, scale: 2 }
      : { source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type },
  );
  const job = await api<{ id: string }>(req, `/projects/${pid}/datasets/import`, {
    upload_id: upload.id,
    dataset_name: name,
    options: { format: "csv", dialect: upload.inspection.dialect, columns },
  });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 })
    .toBe("succeeded");
}

async function connect(page: Page, from: string, fromPort: string, to: string, toPort: string) {
  const src = page.locator(`.react-flow__node[data-id="${from}"] .react-flow__handle.source[data-handleid="${fromPort}"]`);
  const dst = page.locator(`.react-flow__node[data-id="${to}"] .react-flow__handle.target[data-handleid="${toPort}"]`);
  const a = await src.boundingBox();
  const b = await dst.boundingBox();
  if (!a || !b) throw new Error(`handle not visible: ${from}.${fromPort} -> ${to}.${toPort}`);
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, { steps: 12 });
  await page.mouse.up();
  await expect(page.locator(`.react-flow__edge[data-id="${from}.${fromPort}->${to}.${toPort}"]`)).toHaveCount(1);
}

test("build, validate, run a workflow in the editor; inspect outputs; query with SQL", async ({ page }) => {
  test.setTimeout(180_000);
  const req = page.request;
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E workflow ${Date.now()}` });
  await importCsv(req, project.id, "orders.csv", "orders", ["amount"]);
  await importCsv(req, project.id, "customers.csv", "customers");

  await page.goto(`/projects/${project.id}/workflows`);
  // wait for client-side data (=> hydrated) before typing into controlled inputs
  await expect(page.getByText("No workflows yet")).toBeVisible();
  await page.getByLabel("Name").fill("Revenue by segment");
  await expect(page.getByLabel("Name")).toHaveValue("Revenue by segment");
  await page.getByRole("button", { name: "Create workflow" }).click();
  await page.getByRole("link", { name: "Revenue by segment" }).click();
  const palette = page.getByRole("complementary", { name: "Node palette" });
  const inspector = page.getByRole("complementary", { name: "Inspector" });
  await expect(palette.getByRole("button", { name: "Dataset" })).toBeVisible();

  const add = async (title: string) => palette.getByRole("button", { name: title, exact: true }).click();
  await add("Dataset");
  await inspector.getByLabel("Source dataset").selectOption({ label: "orders" });
  await add("Dataset");
  await inspector.getByLabel("Source dataset").selectOption({ label: "customers" });
  await add("Filter rows");
  await add("Join");
  await add("Group & aggregate");
  await add("Export file");
  await page.getByRole("button", { name: "fit view" }).click();

  await connect(page, "source_1", "table", "filter_1", "table");
  await connect(page, "filter_1", "table", "join_1", "left");
  await connect(page, "source_2", "table", "join_1", "right");
  await connect(page, "join_1", "table", "aggregate_1", "table");
  await connect(page, "aggregate_1", "table", "file_1", "table");

  // configure with columns inferred from the connected inputs (after autosave + validation)
  await page.locator('.react-flow__node[data-id="filter_1"]').click();
  await inspector.getByRole("button", { name: "Add predicate" }).click();
  await expect(inspector.locator("select#f-filter_1-predicates-0-column")).toBeVisible({ timeout: 15_000 });
  await inspector.locator("select#f-filter_1-predicates-0-column").selectOption("status");
  await inspector.locator("select#f-filter_1-predicates-0-op").selectOption("eq");
  await inspector.locator("#f-filter_1-predicates-0-value").fill("paid");
  await page.locator('.react-flow__node[data-id="join_1"]').click();
  await inspector.locator("select#f-join_1-how").selectOption("left");
  await inspector.locator("select#f-join_1-expect").selectOption("many_to_one");
  await inspector.getByRole("button", { name: "Add key" }).click();
  await expect(inspector.locator("select#f-join_1-keys-0-left")).toBeVisible({ timeout: 15_000 });
  await expect(inspector.locator("select#f-join_1-keys-0-right")).toBeVisible({ timeout: 15_000 });
  await inspector.locator("select#f-join_1-keys-0-left").selectOption("customer_id");
  await inspector.locator("select#f-join_1-keys-0-right").selectOption("customer_id");
  await page.locator('.react-flow__node[data-id="aggregate_1"]').click();
  await expect(inspector.getByRole("checkbox", { name: "segment" })).toBeVisible({ timeout: 15_000 });
  await inspector.getByRole("checkbox", { name: "segment" }).check();
  await inspector.getByRole("button", { name: "Add aggregation" }).click();
  await inspector.locator("select#f-aggregate_1-aggregations-0-fn").selectOption("sum");
  await expect(inspector.locator("select#f-aggregate_1-aggregations-0-column")).toBeVisible({ timeout: 15_000 });
  await inspector.locator("select#f-aggregate_1-aggregations-0-column").selectOption("amount");
  await inspector.locator("input#f-aggregate_1-aggregations-0-name").fill("revenue");

  await expect(page.getByText("valid", { exact: true })).toBeVisible({ timeout: 20_000 });
  await page.screenshot({ path: "test-results/screens/07-workflow-editor.png", fullPage: true });
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Run · succeeded" })).toBeVisible({ timeout: 60_000 });
  const runs = page.getByRole("table", { name: "Node runs" });
  await expect(runs.getByText("succeeded")).toHaveCount(6);

  await runs.getByRole("button", { name: "aggregate_1" }).click();
  const preview = page.getByRole("table", { name: "Data preview" });
  await expect(preview.getByRole("row", { name: /Retail/ })).toContainText("396.50");
  await expect(preview.getByRole("row", { name: /Wholesale/ })).toContainText("160.00");
  await page.screenshot({ path: "test-results/screens/08-workflow-run.png", fullPage: true });

  // P7.1: download the runnable export bundle of the saved revision (no data by default).
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Export code" }).click()]);
  expect(download.suggestedFilename()).toMatch(/^axiom-workflow-[0-9a-f]{8}-r1\.zip$/);

  // SQL workspace
  await page.getByRole("link", { name: "SQL" }).click();
  await page.getByRole("checkbox", { name: /orders/ }).check();
  await page.getByLabel("SQL query").fill("SELECT status, sum(amount) AS total FROM orders GROUP BY status ORDER BY status");
  await page.getByRole("button", { name: /Run \(Ctrl\+Enter\)/ }).click();
  const results = page.getByRole("table", { name: "Query results" });
  await expect(results.getByRole("row", { name: /paid/ }).first()).toContainText("651.50");
  await page.getByLabel("SQL query").fill("SELECT * FROM read_csv('C:/Windows/win.ini')");
  await page.getByRole("button", { name: /Run \(Ctrl\+Enter\)/ }).click();
  await expect(page.getByRole("alert").filter({ hasText: "sql_rejected" })).toBeVisible();
  await page.screenshot({ path: "test-results/screens/09-sql.png", fullPage: true });
});
