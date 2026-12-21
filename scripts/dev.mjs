#!/usr/bin/env node
// Axiom local launcher: migrate -> start API, runner and web UI on loopback; supervise; shut
// down together. Cross-platform (Windows/macOS/Linux); no shell, so paths with spaces work.
//
//   pnpm dev                     # development UI (next dev)
//   node scripts/dev.mjs --prod  # serve a production build (run `pnpm build` first)
//
// Env: AXIOM_HOME (default ./.axiom), AXIOM_API_PORT (8000), AXIOM_WEB_PORT (3000).
import { spawn, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("..", import.meta.url)));
const prod = process.argv.includes("--prod");
const home = resolve(process.env.AXIOM_HOME ?? join(root, ".axiom"));
const apiPort = Number(process.env.AXIOM_API_PORT ?? 8000);
const webPort = Number(process.env.AXIOM_WEB_PORT ?? 3000);
const HOST = "127.0.0.1";
const isWin = process.platform === "win32";

const env = {
  ...process.env,
  AXIOM_HOME: home,
  AXIOM_API_HOST: HOST,
  AXIOM_API_PORT: String(apiPort),
  AXIOM_API_URL: `http://${HOST}:${apiPort}`,
  NEXT_TELEMETRY_DISABLED: "1",
  PYTHONUNBUFFERED: "1",
};
delete env.AXIOM_SERVICE_TOKEN; // the token file in AXIOM_HOME is authoritative

// Only the API process may see AI provider credentials (optional copilot).
const envWithoutAi = Object.fromEntries(Object.entries(env).filter(([k]) => !/^ANTHROPIC_/i.test(k)));

function log(tag, msg) {
  process.stdout.write(`[${tag}] ${msg}\n`);
}

function portFree(port) {
  return new Promise((res) => {
    const srv = createServer();
    srv.once("error", () => res(false));
    srv.once("listening", () => srv.close(() => res(true)));
    srv.listen(port, HOST);
  });
}

for (const [name, port, envName] of [["API", apiPort, "AXIOM_API_PORT"], ["web", webPort, "AXIOM_WEB_PORT"]]) {
  if (!(await portFree(port))) {
    log("launcher", `Port ${port} (${name}) on ${HOST} is in use. Stop the other process or set ${envName}.`);
    process.exit(1);
  }
}

log("launcher", `AXIOM_HOME=${home}`);
const migrate = spawnSync("uv", ["run", "--locked", "axiom-migrate"], { cwd: root, env, stdio: "inherit" });
if (migrate.status !== 0) {
  log("launcher", "Migration failed; see output above. Did you run `uv sync --locked`?");
  process.exit(migrate.status ?? 1);
}

const webDir = join(root, "apps", "web");
const nextPkg = createRequire(join(webDir, "package.json")).resolve("next/package.json");
const nextBin = join(dirname(nextPkg), "dist", "bin", "next");

const services = [
  { tag: "api", cmd: "uv", args: ["run", "--locked", "axiom-api"], cwd: root, env },
  { tag: "runner", cmd: "uv", args: ["run", "--locked", "axiom-runner"], cwd: root },
  {
    tag: "web",
    cmd: process.execPath,
    args: [nextBin, prod ? "start" : "dev", "--hostname", HOST, "--port", String(webPort)],
    cwd: webDir,
  },
];

const children = new Map();
let shuttingDown = false;

function pipe(stream, tag) {
  let buf = "";
  stream.setEncoding("utf8");
  stream.on("data", (chunk) => {
    buf += chunk;
    const lines = buf.split(/\r?\n/);
    buf = lines.pop() ?? "";
    for (const line of lines) if (line.trim()) log(tag, line);
  });
}

function killTree(child) {
  if (child.exitCode !== null || child.pid === undefined) return;
  if (isWin) spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"], { stdio: "ignore" });
  else child.kill("SIGTERM");
}

function shutdown(code) {
  if (shuttingDown) return;
  shuttingDown = true;
  log("launcher", "Stopping services…");
  // Console Ctrl+C already reaches every child in the process group; give them time to
  // exit gracefully, then force-terminate any remaining process trees.
  if (!isWin) for (const c of children.values()) if (c.exitCode === null) c.kill("SIGINT");
  const deadline = setTimeout(() => {
    for (const c of children.values()) killTree(c);
  }, 8000);
  const wait = setInterval(() => {
    if ([...children.values()].every((c) => c.exitCode !== null || c.signalCode !== null)) {
      clearInterval(wait);
      clearTimeout(deadline);
      log("launcher", "All services stopped.");
      process.exit(code);
    }
  }, 200);
}

for (const svc of services) {
  const child = spawn(svc.cmd, svc.args, { cwd: svc.cwd, env: svc.env ?? envWithoutAi, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
  children.set(svc.tag, child);
  pipe(child.stdout, svc.tag);
  pipe(child.stderr, svc.tag);
  child.on("error", (err) => {
    log(svc.tag, `failed to start: ${err.message}`);
    shutdown(1);
  });
  child.on("exit", (code, signal) => {
    if (!shuttingDown) {
      log(svc.tag, `exited unexpectedly (code=${code} signal=${signal}); stopping all services`);
      shutdown(code || 1);
    }
  });
}

async function waitForHealth() {
  for (let i = 0; i < 120 && !shuttingDown; i++) {
    try {
      const r = await fetch(`http://${HOST}:${apiPort}/api/v1/health`);
      if (r.ok) return true;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

if (await waitForHealth()) {
  log("launcher", `API healthy at http://${HOST}:${apiPort} · UI at http://${HOST}:${webPort} · Ctrl+C to stop`);
}

process.on("SIGINT", () => shutdown(0));
process.on("SIGTERM", () => shutdown(0));
if (isWin) process.on("SIGBREAK", () => shutdown(0));
