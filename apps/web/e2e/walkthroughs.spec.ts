// Performs docs/WALKTHROUGHS.md step by step on the demo data. The expected numbers were computed
// outside Axiom (Python's csv, decimal and statistics modules, and SciPy). If this fails, fix the
// document too. AXIOM_DOC_SHOTS=1 refreshes the screenshots in docs/images.
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import { type Page, expect, test } from "./axe";

const ROOT = resolve(import.meta.dirname, "../../..");

async function shot(page: Page, name: string) {
  if (process.env.AXIOM_DOC_SHOTS) await page.screenshot({ path: join(ROOT, "docs", "images", `${name}.png`) });
}

test("walkthroughs 1 to 4 on the demo data", async ({ page }) => {
  test.setTimeout(300_000);
  await page.setViewportSize({ width: 1280, height: 860 });
  const dir = mkdtempSync(join(tmpdir(), "axiom-e2e-demo-"));
  execFileSync("uv", ["run", "python", "examples/synthetic/commercial.py", "--out", dir, "--rows", "1000", "--seed", "42"], { cwd: ROOT, stdio: "inherit" });

  // 1. From a file to checked data
  const name = `Demo ${Date.now()}`;
  await page.goto("/projects");
  await expect(page.getByText("No projects yet").or(page.getByRole("table", { name: "Projects" }))).toBeVisible({ timeout: 60_000 });
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create project" }).click();
  await page.getByRole("link", { name }).click();
  await page.getByRole("button", { name: "Import data" }).click();
  await page.getByLabel(/Data file/).setInputFiles(join(dir, "orders_1000.csv"));
  await page.getByLabel("Type for column amount").selectOption("decimal"); // money: exact, not binary floating point
  await page.getByRole("button", { name: "Import and create snapshot" }).click();
  await expect(page.getByText("exact · all rows")).toBeVisible({ timeout: 60_000 });
  await page.getByRole("button", { name: "amount", exact: true }).click();
  const numeric = page.getByRole("table", { name: "Numeric summary of amount" });
  await expect(numeric.getByRole("row", { name: /^Mean/ })).toContainText("833.84");
  await expect(numeric.getByRole("row", { name: /^Quantile p50/ })).toContainText("660.81");
  await shot(page, "profile");
  await page.getByRole("tab", { name: "Quality" }).click();
  await page.getByLabel("Rule kind").selectOption("unique");
  await page.getByRole("checkbox", { name: "order_id" }).check();
  await page.getByRole("button", { name: "Add rule" }).click();
  await page.getByRole("button", { name: /Run checks \(1 rule\)/ }).click();
  await expect(page.getByRole("table", { name: "Quality results" }).getByRole("row", { name: /order_id/ })).toContainText(/pass/i, { timeout: 60_000 });

  // 2. Compare two groups
  await page.getByRole("link", { name: "Statistics" }).click();
  await expect(page.getByRole("heading", { name: "Statistical Lab", level: 1 })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByLabel("Dataset", { exact: true })).toHaveValue(/.+/, { timeout: 30_000 });
  await page.getByLabel("Goal").selectOption("compare_groups");
  await page.getByLabel("Outcome / variable").selectOption("amount");
  await page.getByLabel("Groups / second categorical variable").selectOption("is_returned");
  await page.getByRole("button", { name: "Recommend methods" }).click();
  await page.getByRole("button", { name: "Review Welch's t-test" }).click();
  await page.getByRole("button", { name: "Run analysis" }).click();
  const key = page.getByRole("region", { name: "Key results" });
  await expect(key.getByText(/p = 0\.514/)).toBeVisible({ timeout: 60_000 });
  await expect(page.getByLabel("Interpretation").getByText(/not evidence that H0 is true/)).toBeVisible();
  await key.scrollIntoViewIfNeeded();
  await shot(page, "statistical-lab");

  // 3. Build a repeatable workflow
  await page.getByRole("link", { name: "Workflows" }).click();
  await expect(page.getByRole("heading", { name: "Workflows", level: 1 })).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("No workflows yet")).toBeVisible();
  await page.getByLabel("Name").fill("Sales by region");
  await page.getByRole("button", { name: "Create workflow" }).click();
  await page.getByRole("link", { name: "Sales by region" }).click();
  const palette = page.getByRole("complementary", { name: "Node palette" });
  const inspector = page.getByRole("complementary", { name: "Inspector" });
  const add = async (title: string) => palette.getByRole("button", { name: title, exact: true }).click();
  await add("Dataset");
  await inspector.getByLabel("Source dataset").selectOption({ index: 1 });
  await add("Filter rows");
  await add("Group & aggregate");
  // Everything below works from the inspector, so it also works without a mouse.
  const step = inspector.getByLabel("Step to configure");
  await step.selectOption("filter_1");
  await inspector.getByLabel("Input “table” from").selectOption("source_1.table");
  await step.selectOption("aggregate_1");
  await inspector.getByLabel("Input “table” from").selectOption("filter_1.table");
  await expect(page.locator(".react-flow__edge")).toHaveCount(2);
  await page.getByRole("button", { name: "fit view" }).click();
  await step.selectOption("filter_1");
  await inspector.getByRole("button", { name: "Add predicate" }).click();
  await expect(inspector.locator("select#f-filter_1-predicates-0-column")).toBeVisible({ timeout: 15_000 });
  await inspector.locator("select#f-filter_1-predicates-0-column").selectOption("is_returned");
  await inspector.locator("select#f-filter_1-predicates-0-op").selectOption("eq");
  await inspector.locator("#f-filter_1-predicates-0-value").fill("false");
  await step.selectOption("aggregate_1");
  await inspector.getByRole("checkbox", { name: "region" }).check();
  await inspector.getByRole("button", { name: "Add aggregation" }).click();
  await inspector.locator("select#f-aggregate_1-aggregations-0-fn").selectOption("sum");
  await expect(inspector.locator("select#f-aggregate_1-aggregations-0-column")).toBeVisible({ timeout: 15_000 });
  await inspector.locator("select#f-aggregate_1-aggregations-0-column").selectOption("amount");
  await inspector.locator("input#f-aggregate_1-aggregations-0-name").fill("sales");
  await expect(page.getByText("valid", { exact: true })).toBeVisible({ timeout: 20_000 });
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(page.getByRole("tab", { name: "Run · succeeded" })).toBeVisible({ timeout: 60_000 });
  await page.getByRole("table", { name: "Node runs" }).getByRole("button", { name: "aggregate_1" }).click();
  const preview = page.getByRole("table", { name: "Data preview" });
  await expect(preview.getByRole("row", { name: /West/ })).toContainText(/172,?310\.45/);
  await expect(preview.getByRole("row", { name: /East/ })).toContainText(/130,?631\.58/);
  await shot(page, "workflow");
  const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Export code" }).click()]);
  expect(download.suggestedFilename()).toMatch(/\.zip$/);

  // 4. Plan a budget and report it
  await page.getByRole("link", { name: "Decision Lab" }).click();
  await expect(page.getByRole("heading", { name: "Decision Lab", level: 1 })).toBeVisible({ timeout: 30_000 });
  await page.getByLabel("Model name").fill("Marketing mix");
  await page.getByRole("button", { name: "Preview model" }).click();
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(page.getByText(/objective\s+30/)).toBeVisible({ timeout: 60_000 });
  await page.getByRole("link", { name: "Reports" }).click();
  await expect(page.getByRole("heading", { name: "Reports", level: 1 })).toBeVisible({ timeout: 30_000 });
  await page.getByLabel("Report title").fill("Demo report");
  const pick = page.getByLabel("Result to add");
  await expect(pick.locator("option", { hasText: "Decision run" })).toHaveCount(1);
  await pick.selectOption((await pick.locator("option", { hasText: "Decision run" }).getAttribute("value")) ?? "");
  await page.getByRole("button", { name: "Add result" }).click();
  await page.getByRole("button", { name: "Create report" }).click();
  await page.getByRole("button", { name: "Render now" }).click();
  const renders = page.getByRole("list", { name: "Renders" });
  await renders.getByRole("button", { name: "Verify" }).click();
  await expect(page.getByRole("status").filter({ hasText: "verified" })).toBeVisible();
  await shot(page, "report");
});
