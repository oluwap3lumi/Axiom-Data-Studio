import { defineConfig, devices } from "@playwright/test";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

// Each run starts the real launcher (API + runner + UI) against a fresh, throwaway workspace
// on non-default ports, so E2E never touches the developer's .axiom data.
const API_PORT = 8012;
const WEB_PORT = 3012;
const home = process.env.AXIOM_E2E_HOME ?? mkdtempSync(join(tmpdir(), "axiom-e2e-"));
process.env.AXIOM_E2E_HOME = home; // keep stable across Playwright worker processes
// CI (and AXIOM_E2E_PROD=1) tests the production build, i.e. what users run: no on-demand
// route compilation (which took >14 s on loaded Windows runners). Requires `pnpm build`.
const prod = Boolean(process.env.CI) || process.env.AXIOM_E2E_PROD === "1";

export default defineConfig({
  testDir: "./e2e",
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
    command: `node "${resolve(import.meta.dirname, "../../scripts/dev.mjs")}"${prod ? " --prod" : ""}`,
    // The API's health through the UI proxy: ready only when both are up.
    url: `http://127.0.0.1:${WEB_PORT}/api/axiom/health`,
    timeout: 180_000,
    reuseExistingServer: false,
    stdout: "pipe",
    env: { AXIOM_HOME: home, AXIOM_API_PORT: String(API_PORT), AXIOM_WEB_PORT: String(WEB_PORT), AXIOM_AI_PROVIDER: "stub" },
  },
});
