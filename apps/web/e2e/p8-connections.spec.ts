import { type Server, createServer } from "node:http";
import type { AddressInfo } from "node:net";

import { expect, test } from "./axe";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
const TOKEN = "e2e-token-not-a-real-secret";

/** A tiny JSON API on this computer (local mode allows plain HTTP on loopback). */
function fakeApi(): Promise<{ server: Server; base: string }> {
  const server = createServer((req, res) => {
    if (req.headers.authorization !== `Bearer ${TOKEN}`) {
      res.writeHead(401, { "content-type": "application/json" }).end("{}");
      return;
    }
    const body = req.url?.startsWith("/v1/orders")
      ? { data: [1, 2, 3].map((id) => ({ id, region: id % 2 ? "north" : "south", units: id * 10 })) }
      : { service: "fake" };
    res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(body));
  });
  return new Promise((resolve) =>
    server.listen(0, "127.0.0.1", () => resolve({ server, base: `http://127.0.0.1:${(server.address() as AddressInfo).port}/v1` })),
  );
}

test("connections: store a secret, check a REST API, load it twice into one version", async ({ page }) => {
  test.setTimeout(180_000);
  const { server, base } = await fakeApi();
  try {
    const req = page.request;
    await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
    const res = await req.post("/api/axiom/projects", { data: { name: `E2E connections ${Date.now()}` }, headers: H });
    const project = (await res.json()) as { id: string };

    await page.setViewportSize({ width: 1400, height: 1100 });
    await page.goto(`/projects/${project.id}/connections`);
    await expect(page.getByRole("heading", { name: "Connections", level: 1 })).toBeVisible({ timeout: 60_000 });

    await page.getByLabel("Name", { exact: true }).last().fill("Orders API token");
    await page.getByLabel("Value", { exact: true }).fill(TOKEN);
    await page.getByRole("button", { name: "Store secret" }).click();
    await expect(page.getByRole("listitem").filter({ hasText: "Orders API token" })).toContainText("not used");
    await expect(page.getByLabel("Value", { exact: true })).toHaveValue("");

    await page.getByLabel("Name", { exact: true }).first().fill("Orders");
    await page.getByLabel("Kind").selectOption("rest");
    await page.getByLabel("Base URL").fill(base);
    await page.getByLabel("Secret (token)").selectOption({ label: "Orders API token" });
    await page.getByRole("button", { name: "Add connection" }).click();
    await page.getByRole("button", { name: "Check Orders" }).click();
    await expect(page.getByRole("status").filter({ hasText: "succeeded" })).toBeVisible({ timeout: 60_000 });
    await expect(page.getByText("ok", { exact: true })).toBeVisible();

    await page.getByLabel("Connection", { exact: true }).selectOption({ label: "Orders (REST API)" });
    await page.getByLabel("Dataset name").fill("orders");
    await page.getByLabel("Path", { exact: true }).fill("/orders");
    await page.getByLabel("Records path").fill("data");
    await page.getByRole("button", { name: "Add dataset source" }).click();

    const load = page.getByRole("button", { name: "Load now" });
    await load.click();
    await expect(page.getByRole("status").filter({ hasText: "3 rows" })).toBeVisible({ timeout: 60_000 });
    await expect(page.getByRole("link", { name: "orders" })).toBeVisible();
    await load.click();
    await expect(page.getByRole("status").filter({ hasText: "unchanged" })).toBeVisible({ timeout: 60_000 });

    // The token never comes back from the API.
    const secrets = await (await req.get(`/api/axiom/projects/${project.id}/secrets`)).text();
    expect(secrets).not.toContain(TOKEN);
  } finally {
    server.close();
  }
});
