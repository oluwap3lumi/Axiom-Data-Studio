import { type APIRequestContext, expect, test } from "@playwright/test";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
const SHOTS = process.env.AXIOM_E2E_SHOTS;

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

test("decision lab: template → solve → budget revision → sweep → uncertainty → brief → approval", async ({ page }) => {
  test.setTimeout(240_000);
  const req = page.request;
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E decisions ${Date.now()}` });
  await page.setViewportSize({ width: 1400, height: 1300 });
  await page.goto(`/projects/${project.id}/decisions`);
  await expect(page.getByRole("heading", { name: "Decision Lab", level: 1 })).toBeVisible({ timeout: 60_000 });

  // Template with the default rows: ads (3/unit, 2 budget, max 10) and events (5/unit, 4 budget, max 6); budget 20.
  await page.getByLabel("Model name").fill("Marketing mix");
  await page.getByRole("button", { name: "Preview model" }).click();
  await expect(page.getByLabel("Model preview")).toContainText("Maximise");
  await page.getByRole("button", { name: "Create" }).click();
  await expect(page.getByRole("heading", { name: /Marketing mix — revision 1/ })).toBeVisible();

  await page.getByRole("button", { name: "Run", exact: true }).click();
  const decision = page.getByRole("table", { name: "Decision" });
  await expect(decision).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText("objective").first()).toBeVisible();
  await expect(page.getByText(/objective\s+30/)).toBeVisible();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/decisions-solve.png`, fullPage: true });

  // Raise the budget: a new revision, solved again by the runner.
  await page.getByLabel("Limit of cap_budget").fill("40");
  await page.getByRole("button", { name: "Save as revision 2" }).click();
  await expect(page.getByRole("heading", { name: /revision 2/ })).toBeVisible();
  await page.getByLabel("Run label").fill("budget 40");
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(page.getByText(/objective\s+55/)).toBeVisible({ timeout: 60_000 });

  await page.getByRole("tab", { name: "Sweep a limit" }).click();
  await page.getByLabel("Sweep values").fill("0, 10, 20, 40");
  await page.getByLabel("Run label").fill("budget sweep");
  await page.getByRole("button", { name: "Run", exact: true }).click();
  const sweep = page.getByRole("table", { name: "Sweep" });
  await expect(sweep).toBeVisible({ timeout: 60_000 });
  await expect(sweep.getByRole("row")).toHaveCount(5);

  await page.getByRole("tab", { name: "Uncertainty" }).click();
  await page.getByLabel("Distribution mean").fill("3");
  await page.getByLabel("Distribution sd").fill("0.5");
  await page.getByLabel("Draws").fill("2000");
  await page.getByLabel("Run label").fill("ads value uncertainty");
  await page.getByRole("button", { name: "Run", exact: true }).click();
  await expect(page.getByText(/over 2,000 draws \(seed 42\)/)).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText("These results follow from the stated distributions. They are not forecasts or guarantees.")).toBeVisible();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/decisions-mc.png`, fullPage: true });

  // Brief: recommend the budget-40 plan, approve it.
  await page.getByRole("tab", { name: "Decision brief" }).click();
  await page.getByLabel("Brief title").fill("Q3 marketing plan");
  await page.getByLabel("Problem statement").fill("Allocate the Q3 budget across channels.");
  const recommended = page.getByLabel("Recommended run");
  const option = await recommended.locator("option", { hasText: "budget 40" }).getAttribute("value");
  await recommended.selectOption(option ?? "");
  await page.getByLabel("Uncertainty run").selectOption({ index: 1 });
  await page.getByRole("button", { name: "Create draft brief" }).click();
  const briefs = page.getByRole("list", { name: "Briefs" });
  await expect(briefs).toContainText("draft");
  await page.getByLabel("Decided by for Q3 marketing plan").fill("Dana (CFO)");
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(briefs).toContainText("approved by Dana (CFO)");
  await expect(page.getByText("Approving records a human decision. Axiom does not act on it.")).toBeVisible();
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/decisions-brief.png`, fullPage: true });

  const href = await page.getByRole("link", { name: "Report (.html)" }).getAttribute("href");
  const html = await (await req.get(href ?? "")).text();
  expect(html).toContain("Q3 marketing plan");
  expect(html).toContain("Dana (CFO)");
  expect(html).toContain("revision 2");
});
