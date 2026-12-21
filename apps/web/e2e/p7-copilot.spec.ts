import { type APIRequestContext, expect, test } from "@playwright/test";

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
  activities: [{ name: "ads", value: 3, usage: { budget: 2 }, max_qty: 10 }],
  resources: [{ name: "budget", capacity: 20, unit: "k$" }],
};

// Playwright's server runs the deterministic stub provider: not an AI model, no key, no network.
test("copilot: consent → approve sharing → stored value shown, invented number withheld", async ({ page }) => {
  test.setTimeout(180_000);
  const req = page.request;
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E copilot ${Date.now()}` });
  const model = await api<{ id: string }>(req, `/projects/${project.id}/decision-models`, { name: "Channel mix", template: TEMPLATE });
  const job = await api<{ id: string }>(req, `/decision-models/${model.id}/runs`, { config: { kind: "solve" }, label: "baseline" });
  await expect
    .poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 60_000 })
    .toBe("succeeded");

  await page.setViewportSize({ width: 1400, height: 1100 });
  await page.goto(`/projects/${project.id}/copilot`);
  await expect(page.getByRole("heading", { name: "Copilot", level: 1 })).toBeVisible({ timeout: 60_000 });
  await expect(page.getByText("Test stub (not an AI model)")).toBeVisible();
  const start = page.getByRole("button", { name: "Start conversation" });
  await expect(start).toBeDisabled();
  await page.getByLabel(/I agree to send/).check();
  await start.click();

  await page.getByLabel("Message", { exact: true }).fill("Summarise the latest result");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const requests = page.getByRole("list", { name: "Requests" });
  await expect(requests).toContainText("needs your approval");
  await expect(requests).toContainText("Objective value");
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/copilot-approval.png`, fullPage: true });
  await requests.getByRole("button", { name: /^Approve/ }).click();
  await expect(requests).toContainText("approved to send");
  await page.getByRole("button", { name: "Send decision and continue" }).click();

  const answer = page.getByRole("list", { name: "Messages" }).getByRole("listitem").last();
  await expect(answer).toContainText("The first shared value is 30"); // 10 ads at 3 each, 20 budget
  await expect(answer).toContainText("number withheld");
  await expect(answer).not.toContainText("0.9173");
  await page.getByRole("button", { name: "Show what was sent" }).click();
  await expect(page.getByLabel("Raw messages")).toContainText("Summarise the latest result");
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/copilot-answer.png`, fullPage: true });
});
