// Server mode end to end: sign-in at a real OpenID provider (Keycloak) through the BFF,
// session cookie, project roles in the UI, the audit page, and sign-out.
import { type Browser, type Page, expect, test } from "@playwright/test";

import { axeViolations } from "../e2e/axe";

const PASSWORD = "test-only-password"; // public test value from deploy/test/keycloak

async function signIn(page: Page, username: string, returnTo = "/projects") {
  await page.goto(returnTo);
  // Signed out: the app sends the browser to the provider's login form.
  await page.waitForURL(/\/realms\/axiom-test\/protocol\/openid-connect\/auth/);
  await page.getByRole("textbox", { name: "Username or email" }).fill(username);
  await page.getByRole("textbox", { name: "Password", exact: true }).fill(PASSWORD);
  await page.getByRole("button", { name: "Sign In", exact: true }).click();
  await page.waitForURL((url) => url.host === "127.0.0.1:3013" && url.pathname === returnTo);
}

async function createProject(page: Page, name: string) {
  // Client-fetched content proves hydration has finished before typing.
  await expect(page.getByText("No projects yet").or(page.getByRole("table", { name: "Projects" }))).toBeVisible();
  await page.getByLabel("Name", { exact: true }).fill(name);
  await page.getByRole("button", { name: "Create project" }).click();
  await page.getByRole("link", { name }).click();
  await expect(page.getByRole("heading", { name, level: 1 })).toBeVisible();
}

async function newUser(browser: Browser, username: string, returnTo?: string) {
  const context = await browser.newContext();
  const page = await context.newPage();
  await signIn(page, username, returnTo);
  return page;
}

test("sign in, share a project read-only, see the audit log, sign out", async ({ browser }) => {
  const ada = await newUser(browser, "ada");
  await expect(ada.getByText(/Signed in as/)).toContainText("Ada Test");
  const cookies = await ada.context().cookies();
  const session = cookies.find((c) => c.name === "axiom_session");
  expect(session?.httpOnly).toBe(true);
  expect(session?.sameSite).toBe("Lax");

  // Grace signs in once so that Ada can add her.
  const grace = await newUser(browser, "grace");
  await expect(grace.getByText(/Signed in as/)).toContainText("Grace Test");

  await createProject(ada, "Shared review");
  await ada.getByRole("link", { name: "Members & audit" }).click();
  await ada.getByLabel("E-mail address").fill("grace@example.org");
  await ada.getByLabel("Role", { exact: true }).selectOption("viewer");
  await ada.getByRole("button", { name: "Add or update" }).click();
  await expect(ada.getByLabel("Role of grace@example.org")).toHaveValue("viewer");
  const projectUrl = ada.url().replace(/\/members$/, "");

  await grace.goto(projectUrl);
  await expect(grace.getByRole("status").filter({ hasText: "You can view this project but not change it" })).toBeVisible();
  await expect(grace.getByRole("link", { name: "Members & audit" })).toHaveCount(0);

  await ada.reload();
  const audit = ada.getByRole("table", { name: /audit events/i });
  await expect(audit).toContainText("POST /projects/{project_id}/members");
  expect(await axeViolations(ada)).toEqual([]);

  await grace.getByRole("button", { name: "Sign out", exact: true }).click();
  // ADR-022: then the provider's own sign-out (Keycloak asks to confirm without an ID token).
  await grace.waitForURL(/\/protocol\/openid-connect\/logout/);
  await grace.locator("#kc-logout").click();
  await grace.waitForURL(/\/sign-in\?signed_out=1/);
  await expect(grace.getByText("You have signed out.")).toBeVisible();
  expect(await axeViolations(grace)).toEqual([]);
  const res = await grace.request.get("/api/axiom/me");
  expect(res.status()).toBe(401);
});

test("people outside a project cannot open it", async ({ browser }) => {
  const ada = await newUser(browser, "ada");
  await createProject(ada, "Private plans");
  const projectId = new URL(ada.url()).pathname.split("/")[2];
  const grace = await newUser(browser, "grace");
  await expect(grace.getByText("No projects yet").or(grace.getByRole("table", { name: "Projects" }))).toBeVisible();
  await expect(grace.getByText("Private plans")).toHaveCount(0);
  const res = await grace.request.get(`/api/axiom/projects/${projectId}`);
  expect(res.status()).toBe(404);
});
