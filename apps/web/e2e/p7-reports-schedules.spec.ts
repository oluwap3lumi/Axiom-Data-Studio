import { type APIRequestContext, expect, test } from "./axe";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
const SHOTS = process.env.AXIOM_E2E_SHOTS;

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

const TEMPLATE = {
  template: "resource_allocation",
  value_unit: "k$",
  activities: [
    { name: "ads", value: 3, usage: { budget: 2 }, max_qty: 10 },
    { name: "events", value: 5, usage: { budget: 4, staff: 1 }, max_qty: 6 },
  ],
  resources: [
    { name: "budget", capacity: 20, unit: "k$" },
    { name: "staff", capacity: 4, unit: "people" },
  ],
};

test("reports quote stored results and verify; schedules preview, create and pause", async ({ page }) => {
  test.setTimeout(180_000);
  const req = page.request;
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E reports ${Date.now()}` });
  const model = await api<{ id: string }>(req, `/projects/${project.id}/decision-models`, { name: "Channel mix", template: TEMPLATE });
  const job = await api<{ id: string }>(req, `/decision-models/${model.id}/runs`, { config: { kind: "solve" }, label: "baseline" });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 60_000 })
    .toBe("succeeded");

  await page.setViewportSize({ width: 1400, height: 1100 });
  await page.goto(`/projects/${project.id}/reports`);
  await expect(page.getByRole("heading", { name: "Reports", level: 1 })).toBeVisible({ timeout: 60_000 });
  await page.getByLabel("Report title").fill("Q3 channel plan");
  await page.getByLabel("Report summary").fill("Budget allocation for Q3.");
  const pick = page.getByLabel("Result to add");
  const option = await pick.locator("option", { hasText: "Decision run" }).first().getAttribute("value");
  await pick.selectOption(option ?? "");
  await page.getByRole("button", { name: "Add result" }).click();
  await page.getByLabel("Text to add").fill("Staff capacity is the binding constraint.");
  await page.getByRole("button", { name: "Add text" }).click();
  await expect(page.getByRole("list", { name: "Report sections" }).getByRole("listitem")).toHaveCount(2);
  await page.getByRole("button", { name: "Create report" }).click();
  await expect(page.getByRole("heading", { name: /Renders of “Q3 channel plan”/ })).toBeVisible();

  await page.getByRole("button", { name: "Render now" }).click();
  const renders = page.getByRole("list", { name: "Renders" });
  await expect(renders.getByRole("listitem")).toHaveCount(1, { timeout: 30_000 });
  await expect(renders).toContainText("1 evidence artifact");
  await renders.getByRole("button", { name: "Verify" }).click();
  await expect(page.getByRole("status").filter({ hasText: "verified" })).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "3 of 3 files signed and unchanged" })).toBeVisible();
  const html = await (await req.get((await renders.getByRole("link", { name: "HTML" }).getAttribute("href")) ?? "")).text();
  expect(html).toContain("Q3 channel plan");
  expect(html).toContain("sha256");
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/reports.png`, fullPage: true });

  await page.getByRole("link", { name: "Schedules" }).click();
  await expect(page.getByRole("heading", { name: "Schedules", level: 1 })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByRole("note")).toContainText("only while the Axiom runner is running");
  await page.getByLabel("Schedule name").fill("Weekly plan report");
  const target = page.getByLabel("What to run");
  await target.selectOption((await target.locator("option", { hasText: "Q3 channel plan" }).getAttribute("value")) ?? "");
  await page.getByLabel("Repeat").selectOption("weekly");
  await page.getByLabel("Time of day").fill("08:30");
  await page.getByLabel("Time zone").selectOption("Europe/London");
  await page.getByRole("button", { name: "Preview" }).click();
  const next = page.getByRole("list", { name: "Next runs" });
  await expect(next.getByRole("listitem")).toHaveCount(5);
  await expect(next.getByRole("listitem").first()).toContainText("08:30");
  await page.getByRole("button", { name: "Create schedule" }).click();
  await expect(page.getByText("Weekly plan report")).toBeVisible();
  await expect(page.getByText(/Next run:\s+\S+/)).toBeVisible();
  await expect(page.getByText("active", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Pause" }).click();
  await expect(page.getByText("paused", { exact: true }).first()).toBeVisible();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/schedules.png`, fullPage: true });
  await page.getByRole("button", { name: "Resume" }).click();
  await expect(page.getByText("active", { exact: true })).toBeVisible();
});
