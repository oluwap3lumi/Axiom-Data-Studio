import { expect, test } from "@playwright/test";
import { resolve } from "node:path";

const FIXTURE = resolve(import.meta.dirname, "../../../tests/fixtures/orders_golden.csv");
const MALFORMED = resolve(import.meta.dirname, "../../../tests/fixtures/orders_malformed.csv");

test("create project → import CSV → confirm schema → snapshot → profile → preview → reload", async ({ page }) => {
  const name = `E2E commercial ${Date.now()}`;
  await page.goto("/projects");
  // client-fetched content proves hydration has finished before we type
  await expect(page.getByText("No projects yet").or(page.getByRole("table", { name: "Projects" }))).toBeVisible({ timeout: 60_000 });
  await expect(page.getByRole("heading", { name: "Projects", level: 1 })).toBeVisible();

  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create project" }).click();
  await page.getByRole("link", { name }).click();
  await expect(page.getByRole("heading", { name, level: 1 })).toBeVisible();
  await expect(page.getByText("No datasets in this project")).toBeVisible();

  await page.getByRole("button", { name: "Import data" }).click();
  await page.getByLabel(/Data file/).setInputFiles(FIXTURE);
  const schema = page.getByRole("table", { name: "Confirm column schema" });
  await expect(schema).toBeVisible();
  await expect(page.getByLabel("Type for column amount")).toHaveValue("float");
  await expect(page.getByLabel("Type for column order_date")).toHaveValue("date");
  await page.getByLabel("Unit for amount").fill("USD");
  await page.screenshot({ path: "test-results/screens/01-import-schema.png", fullPage: true });
  await page.getByRole("button", { name: "Import and create snapshot" }).click();

  // Navigates to the dataset once the import job succeeds; profile job runs after.
  await expect(page.getByRole("heading", { name: "orders_golden", level: 1 })).toBeVisible({ timeout: 45_000 });
  await expect(page.getByText("exact · all rows")).toBeVisible({ timeout: 45_000 });
  const summary = page.getByRole("region", { name: "Dataset profile" });
  await expect(summary.getByText("Duplicate rows")).toBeVisible();
  await expect(summary).toContainText("identical to an earlier row");
  await expect(page.getByRole("table", { name: "Column overview" }).getByRole("row")).toHaveCount(8); // header + 7

  await page.getByRole("button", { name: "amount", exact: true }).click();
  const numeric = page.getByRole("table", { name: "Numeric summary of amount" });
  await expect(numeric.getByRole("row", { name: /^Mean/ })).toContainText("113.107");
  await expect(numeric.getByRole("row", { name: /^Quantile p75/ })).toContainText("160.375");
  await expect(page.getByRole("img", { name: "Histogram of amount" })).toBeVisible();
  await page.screenshot({ path: "test-results/screens/02-profile.png", fullPage: true });

  await page.getByRole("tab", { name: "Preview" }).click();
  const preview = page.getByRole("table", { name: "Data preview" });
  await expect(preview.getByRole("cell", { name: "Nörd" })).toBeVisible();
  await expect(preview.getByText("null").first()).toBeVisible();
  await page.screenshot({ path: "test-results/screens/03-preview.png", fullPage: true });

  await expect(page.getByRole("link", { name: /Normalized snapshot \(Parquet\)/ })).toHaveCount(0); // only on profile tab
  await page.getByRole("tab", { name: "Profile" }).click();
  const parquet = page.getByRole("link", { name: /Normalized snapshot \(Parquet\)/ });
  const href = await parquet.getAttribute("href");
  const dl = await page.request.get(href ?? "");
  expect(dl.status()).toBe(200);
  expect(dl.headers()["x-content-digest"]).toMatch(/^sha256:/);

  await page.reload();
  await expect(page.getByText("exact · all rows")).toBeVisible();
});

test("malformed rows are rejected with line evidence, never silently dropped", async ({ page }) => {
  const name = `E2E malformed ${Date.now()}`;
  await page.goto("/projects");
  // client-fetched content proves hydration has finished before we type
  await expect(page.getByText("No projects yet").or(page.getByRole("table", { name: "Projects" }))).toBeVisible({ timeout: 60_000 });
  await page.getByLabel("Name").fill(name);
  await page.getByRole("button", { name: "Create project" }).click();
  await page.getByRole("link", { name }).click();
  await page.getByRole("button", { name: "Import data" }).click();
  await page.getByLabel(/Data file/).setInputFiles(MALFORMED);
  await expect(page.getByText("inconsistent_rows")).toBeVisible();
  await page.getByLabel("Type for column order_date").selectOption("date");
  await page.getByLabel("Type for column amount").selectOption("float");
  await page.getByRole("button", { name: "Import and create snapshot" }).click();
  await expect(page.getByRole("tab", { name: "Rejected records (3)" })).toBeVisible({ timeout: 45_000 });
  await page.getByRole("tab", { name: "Rejected records (3)" }).click();
  const rej = page.getByRole("table", { name: "Rejected lines" });
  await expect(rej.getByRole("row")).toHaveCount(4);
  await expect(rej).toContainText("TOO MANY COLUMNS");
  await page.screenshot({ path: "test-results/screens/04-rejects.png", fullPage: true });
});

test("BFF rejects cross-origin mutations", async ({ request }) => {
  const r = await request.post("/api/axiom/projects", {
    data: { name: "csrf attempt" },
    headers: { origin: "http://evil.example", "x-axiom-csrf": "1" },
  });
  expect(r.status()).toBe(403);
});
