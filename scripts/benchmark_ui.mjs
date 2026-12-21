#!/usr/bin/env node
// Time every page of the production UI against a real API and runner, on synthetic data.
//   corepack pnpm build && node scripts/benchmark_ui.mjs [--rows 100000] [--repeat 5]
// Per page: median and slowest time until the page heading is visible and the network is idle,
// plus the JavaScript transferred on a first visit. Each load uses a fresh browser context (no
// cache). "Network idle" includes a fixed 500 ms quiet period, which is subtracted.
import { spawn, spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { cpus, tmpdir, totalmem, type } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("..", import.meta.url)));
const { chromium } = createRequire(join(root, "apps", "web", "package.json"))("@playwright/test");
const arg = (name, fallback) => Number(process.argv[process.argv.indexOf(`--${name}`) + 1] || fallback);
const rows = process.argv.includes("--rows") ? arg("rows", 100_000) : 100_000;
const repeat = process.argv.includes("--repeat") ? arg("repeat", 5) : 5;
const [apiPort, webPort] = [8032, 3032];
const base = `http://127.0.0.1:${webPort}`;
const H = { origin: base, "x-axiom-csrf": "1" };
const dir = mkdtempSync(join(tmpdir(), "axiom-ui-bench-"));
const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];

async function call(path, init = {}) {
  const r = await fetch(`${base}/api/axiom${path}`, { ...init, headers: { ...H, ...init.headers } });
  if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`);
  return r.json();
}
const post = (path, body) => call(path, { method: "POST", body: JSON.stringify(body), headers: { "content-type": "application/json" } });
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
async function finished(id) {
  for (;;) {
    const job = await call(`/jobs/${id}`);
    if (job.state === "succeeded") return job;
    if (["failed", "cancelled", "interrupted"].includes(job.state)) throw new Error(`job ${id}: ${job.state}`);
    await pause(250);
  }
}

const env = { ...process.env, AXIOM_HOME: join(dir, "home"), AXIOM_API_PORT: String(apiPort), AXIOM_WEB_PORT: String(webPort), AXIOM_AI_PROVIDER: "off" };
const app = spawn(process.execPath, [join(root, "scripts", "dev.mjs"), "--prod"], { cwd: root, env, stdio: "ignore" });
let browser;
try {
  for (let i = 0; ; i++) {
    try {
      await call("/health");
      break;
    } catch (e) {
      if (i > 240 || app.exitCode !== null) throw e;
      await pause(500);
    }
  }
  spawnSync("uv", ["run", "python", "examples/synthetic/commercial.py", "--out", dir, "--rows", String(rows)], { cwd: root });
  const project = await post("/projects", { name: "UI benchmark" });
  const upload = await call(`/projects/${project.id}/uploads`, {
    method: "POST",
    body: readFileSync(join(dir, `orders_${rows}.csv`)),
    headers: { "content-type": "application/octet-stream", "x-axiom-filename": "orders.csv" },
  });
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await post(`/projects/${project.id}/datasets/import`, { upload_id: upload.id, dataset_name: "orders", options: { format: "csv", dialect: upload.inspection.dialect, columns } });
  await finished(job.id);
  const { items } = await call(`/projects/${project.id}/datasets`);
  // Opening the dataset queues its profile; let the job finish so that pages are timed, not jobs.
  browser = await chromium.launch();
  const warm = await browser.newPage();
  await warm.goto(`${base}/projects/${project.id}/datasets/${items[0].id}`);
  await warm.getByText("exact · all rows").waitFor({ timeout: 120_000 });
  await warm.close();

  const p = `/projects/${project.id}`;
  const pages = ["/projects", p, `${p}/datasets/${items[0].id}`, ...["sql", "workflows", "lab", "models", "causal", "mechanistic", "qualitative", "decisions", "reports", "schedules", "copilot"].map((s) => `${p}/${s}`)];
  console.log(`${cpus()[0].model.trim()}, ${cpus().length} threads, ${(totalmem() / 2 ** 30).toFixed(1)} GiB, ${type()}, Node ${process.version}, Chromium ${browser.version()}; ${rows} rows; ${repeat} loads per page`);
  console.log("page | median ms | slowest ms | JS KiB");
  for (const path of pages) {
    const times = [];
    let js = 0;
    for (let i = 0; i < repeat; i++) {
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      const page = await context.newPage();
      const sizes = [];
      page.on("requestfinished", (r) => {
        if (r.resourceType() === "script") sizes.push(r.sizes().then((s) => s.responseBodySize));
      });
      const start = performance.now();
      await page.goto(base + path, { waitUntil: "networkidle" });
      await page.getByRole("heading", { level: 1 }).waitFor();
      times.push(performance.now() - start - 500);
      js = (await Promise.all(sizes)).reduce((a, b) => a + b, 0);
      await context.close();
    }
    const label = path.replace(project.id, ":id").replace(items[0].id, ":dataset");
    console.log(`${label} | ${median(times).toFixed(0)} | ${Math.max(...times).toFixed(0)} | ${(js / 1024).toFixed(0)}`);
  }
} finally {
  await browser?.close();
  if (process.platform === "win32") spawnSync("taskkill", ["/pid", String(app.pid), "/T", "/F"], { stdio: "ignore" });
  else app.kill("SIGTERM");
}
