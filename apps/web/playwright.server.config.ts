import { defineConfig, devices } from "@playwright/test";
import { randomBytes } from "node:crypto";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

// Server mode (P8) in a real browser: the launcher with AXIOM_AUTH=oidc against the test
// Keycloak from deploy/test/compose.yaml (start it first). Fixed public test values only.
// Production build required (`pnpm build`).
const API_PORT = 8013;
const WEB_PORT = 3013;
const home = process.env.AXIOM_E2E_SERVER_HOME ?? mkdtempSync(join(tmpdir(), "axiom-e2e-server-"));
process.env.AXIOM_E2E_SERVER_HOME = home;
const keycloak = process.env.AXIOM_TEST_KEYCLOAK_URL ?? "http://127.0.0.1:8180";

export default defineConfig({
  testDir: "./e2e-server",
  timeout: 90_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: `http://127.0.0.1:${WEB_PORT}`,
    trace: "retain-on-failure",
    ...devices["Desktop Chrome"],
    viewport: { width: 1440, height: 900 },
  },
  webServer: {
    command: `node "${resolve(import.meta.dirname, "../../scripts/dev.mjs")}" --prod`,
    url: `http://127.0.0.1:${WEB_PORT}/api/axiom/health`,
    timeout: 180_000,
    reuseExistingServer: false,
    stdout: "pipe",
    env: {
      AXIOM_HOME: home,
      AXIOM_API_PORT: String(API_PORT),
      AXIOM_WEB_PORT: String(WEB_PORT),
      AXIOM_AUTH: "oidc",
      AXIOM_PUBLIC_URL: `http://127.0.0.1:${WEB_PORT}`,
      // One computer, no TLS proxy: http only with this explicit test-only switch (ADR-021).
      AXIOM_ALLOW_LOOPBACK_HTTP: "1",
      AXIOM_OIDC_ISSUER: `${keycloak}/realms/axiom-test`,
      AXIOM_OIDC_CLIENT_ID: "axiom",
      AXIOM_OIDC_CLIENT_SECRET: "test-only-client-secret",
      AXIOM_ADMIN_EMAILS: "ada@example.org",
      // ADR-025: server mode needs operator-supplied keys. Random per run; the client secret
      // above is a marked test value, allowed only with this test-only switch.
      AXIOM_SECRETS_KEY: randomBytes(32).toString("base64"),
      AXIOM_SIGNING_KEY: randomBytes(32).toString("base64"),
      AXIOM_ALLOW_TEST_SECRETS: "1",
      AXIOM_ALLOW_UNSANDBOXED_JOBS: "1",
    },
  },
});
