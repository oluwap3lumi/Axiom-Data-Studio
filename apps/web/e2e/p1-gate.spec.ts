import { type Page, expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const ROOT = resolve(import.meta.dirname, "../../..");
const FIXTURE_CSV = join(ROOT, "tests/fixtures/orders_golden.csv");

// Build the golden XLSX with the same tested Python builder used by the backend tests.
function buildXlsx(): string {
  const out = join(mkdtempSync(join(tmpdir(), "axiom-e2e-xlsx-")), "orders_golden.xlsx");
  execFileSync(
    "uv",
    ["run", "python", "-c", `from tests.fixture_builders import write_golden_xlsx; from pathlib import Path; write_golden_xlsx(Path(r"${out}"), header_row=2)`],
    { cwd: ROOT, stdio: "inherit" },
  );
  return out;
}

async function newProject(page: Page, label: string) {
  const name = `${label} ${Date.now()}`;
  await page.goto("/projects");
  // client-fetched content proves hydration has finished before we type
  await expect(page.getByText("No projects yet").or(page.getByRole("table", { name: "Projects" }))).toBeVisible({ timeout: 60_000 });
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create project" }).click();
  await page.getByRole("link", { name }).click();
  await expect(page.getByRole("heading", { name, level: 1 })).toBeVisible();
}

test("XLSX: choose worksheet + header row → snapshot → profile equals CSV golden values", async ({ page }) => {
  const xlsx = buildXlsx();
  await newProject(page, "E2E xlsx");
  await page.getByRole("button", { name: "Import data" }).click();
  await page.getByLabel(/Data file/).setInputFiles(xlsx);
  await expect(page.getByText("XLSX", { exact: true })).toBeVisible();
  // header is on row 2 (row 1 is a title): fix the header row and re-inspect
  await page.getByLabel("Header row").fill("2");
  await page.getByRole("button", { name: "Re-inspect" }).click();
  await expect(page.getByLabel("Type for column order_date")).toHaveValue("date");
  await expect(page.getByLabel("Sheet")).toHaveValue("Orders");
  await page.screenshot({ path: "test-results/screens/05-xlsx-import.png", fullPage: true });
  await page.getByRole("button", { name: "Import and create snapshot" }).click();
  await expect(page.getByText("exact · all rows")).toBeVisible({ timeout: 45_000 });
  await page.getByRole("button", { name: "amount", exact: true }).click();
  const numeric = page.getByRole("table", { name: "Numeric summary of amount" });
  await expect(numeric.getByRole("row", { name: /^Mean/ })).toContainText("113.107");
});

test("quality checks, exports, sampled profile and scatter", async ({ page }) => {
  await newProject(page, "E2E quality");
  await page.getByRole("button", { name: "Import data" }).click();
  await page.getByLabel(/Data file/).setInputFiles(FIXTURE_CSV);
  await page.getByRole("button", { name: "Import and create snapshot" }).click();
  await expect(page.getByText("exact · all rows")).toBeVisible({ timeout: 45_000 });

  // exports produced by the profile job
  for (const label of ["Profile (CSV)", "Profile summary (HTML)"]) {
    const href = await page.getByRole("link", { name: label }).getAttribute("href");
    const r = await page.request.get(href ?? "");
    expect(r.status()).toBe(200);
  }

  // scatter (exact: 6 complete pairs)
  await page.getByLabel("Y axis").selectOption("quantity");
  await page.getByLabel("X axis").selectOption("amount");
  await expect(page.getByText("All 6 rows with finite values in both columns.")).toBeVisible();

  // quality: not-null(amount) and unique(order_id)
  await page.getByRole("tab", { name: "Quality" }).click();
  await page.getByLabel("Rule column").selectOption("amount");
  await page.getByRole("button", { name: "Add rule" }).click();
  await page.getByLabel("Rule kind").selectOption("unique");
  await page.getByRole("checkbox", { name: "order_id" }).check();
  await page.getByRole("button", { name: "Add rule" }).click();
  await page.getByRole("button", { name: /Run checks \(2 rules\)/ }).click();
  const results = page.getByRole("table", { name: "Quality results" });
  await expect(results).toBeVisible({ timeout: 45_000 });
  await expect(results.getByRole("row", { name: /amount is never null/ })).toContainText("12.50%");
  await expect(results.getByRole("row", { name: /\(order_id\) is unique/ })).toContainText("duplicate key groups: 1");
  await page.screenshot({ path: "test-results/screens/06-quality.png", fullPage: true });

  // sampled re-run on an 8-row dataset falls back to exact with an explicit notice
  await page.getByRole("tab", { name: "Profile" }).click();
  await page.getByLabel("Profile mode").selectOption("sample");
  await page.getByLabel("Sample rows").fill("1000");
  await page.getByRole("button", { name: "Re-run profile" }).click();
  await expect(page.getByText(/all rows were profiled exactly/)).toBeVisible({ timeout: 45_000 });
});
