#!/usr/bin/env node
// Axiom local launcher: migrate -> start API, runner and web UI on loopback; supervise; shut
// down together. Cross-platform (Windows/macOS/Linux); no shell, so paths with spaces work.
//
//   pnpm dev                     # development UI (next dev)
//   node scripts/dev.mjs --prod  # serve a production build (run `pnpm build` first)
//   --open                       # open the browser once Axiom is ready
//
// The same file is the launcher of a release (launcher/axiom.mjs beside release.json). There it
// uses the bundled wheels and UI, creates .venv on first start, and keeps data in the user's
// application-data folder.
//
// Env: AXIOM_HOME (default ./.axiom, or per user in a release), AXIOM_API_PORT (8000),
// AXIOM_WEB_PORT (3000).
import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { createServer } from "node:net";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("..", import.meta.url)));
const prod = process.argv.includes("--prod");
const release = existsSync(join(root, "release.json"));
const isWin = process.platform === "win32";

function userDataDir() {
  if (isWin) return join(process.env.LOCALAPPDATA ?? join(homedir(), "AppData", "Local"), "AxiomDataStudio");
  if (process.platform === "darwin") return join(homedir(), "Library", "Application Support", "AxiomDataStudio");
  return join(process.env.XDG_DATA_HOME ?? join(homedir(), ".local", "share"), "axiom-data-studio");
}

const home = resolve(process.env.AXIOM_HOME || (release ? userDataDir() : join(root, ".axiom")));
const apiPort = Number(process.env.AXIOM_API_PORT ?? 8000);
const webPort = Number(process.env.AXIOM_WEB_PORT ?? 3000);
const HOST = "127.0.0.1";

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

// Only the API process may see AI provider credentials (optional copilot) and the sign-in
// client secret (server mode).
const envWithoutAi = Object.fromEntries(
  Object.entries(env).filter(([k]) => !/^ANTHROPIC_/i.test(k) && k.toUpperCase() !== "AXIOM_OIDC_CLIENT_SECRET"),
);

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

// Release only: create .venv from the bundled wheels and hash-locked requirements. Repeated
// only when the release's Python files change or an earlier attempt did not finish.
function installRelease() {
  const wheels = readdirSync(join(root, "wheels")).filter((f) => f.endsWith(".whl")).sort();
  const hash = createHash("sha256").update(readFileSync(join(root, "requirements.txt")));
  for (const w of wheels) hash.update(readFileSync(join(root, "wheels", w)));
  const stamp = hash.digest("hex");
  const marker = join(root, ".venv", "axiom-release.txt");
  if (existsSync(marker) && readFileSync(marker, "utf8") === stamp) return;
  log("launcher", "First start: downloading the Python packages. This happens once and needs the internet.");
  const venv = join(root, ".venv");
  const python = join(venv, isWin ? "Scripts/python.exe" : "bin/python");
  const pip = ["pip", "install", "--python", python];
  const steps = [
    ["venv", "--clear", "--python", "3.11", venv],
    [...pip, "--require-hashes", "-r", join(root, "requirements.txt")],
    [...pip, "--no-deps", ...wheels.map((w) => join(root, "wheels", w))],
  ];
  for (const args of steps) {
    const r = spawnSync("uv", args, { cwd: root, stdio: "inherit" });
    if (r.error) log("launcher", "uv was not found. Install it from https://docs.astral.sh/uv/ and try again.");
    if (r.status !== 0) process.exit(r.status ?? 1);
  }
  writeFileSync(marker, stamp);
}

// How to run one of Axiom's Python commands.
function python(name) {
  if (release) return { cmd: join(root, ".venv", isWin ? `Scripts/${name}.exe` : `bin/${name}`), args: [], cwd: root };
  return { cmd: "uv", args: ["run", "--locked", name], cwd: root };
}

function web() {
  if (release) {
    const dir = join(root, "web");
    return { cmd: process.execPath, args: [join(dir, "server.js")], cwd: dir, env: { ...envWithoutAi, HOSTNAME: HOST, PORT: String(webPort), NODE_ENV: "production" } };
  }
  const dir = join(root, "apps", "web");
  const nextPkg = createRequire(join(dir, "package.json")).resolve("next/package.json");
  const nextBin = join(dirname(nextPkg), "dist", "bin", "next");
  return { cmd: process.execPath, args: [nextBin, prod ? "start" : "dev", "--hostname", HOST, "--port", String(webPort)], cwd: dir };
}

if (release) installRelease();
log("launcher", `AXIOM_HOME=${home}`);
const m = python("axiom-migrate");
const migrate = spawnSync(m.cmd, m.args, { cwd: m.cwd, env: envWithoutAi, stdio: "inherit" });
if (migrate.status !== 0) {
  log("launcher", release ? "Migration failed; see output above." : "Migration failed; see output above. Did you run `uv sync --locked`?");
  process.exit(migrate.status ?? 1);
}

const services = [
  { tag: "api", ...python("axiom-api"), env },
  { tag: "runner", ...python("axiom-runner") },
  { tag: "web", ...web() },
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

// Registered before waiting, so Ctrl+C during start-up also stops every service.
process.on("SIGINT", () => shutdown(0));
process.on("SIGTERM", () => shutdown(0));
if (isWin) process.on("SIGBREAK", () => shutdown(0));

function openBrowser(url) {
  const [cmd, args] = isWin ? ["explorer.exe", [url]] : process.platform === "darwin" ? ["open", [url]] : ["xdg-open", [url]];
  const child = spawn(cmd, args, { stdio: "ignore", detached: true });
  child.on("error", () => log("launcher", `Open ${url} in your browser.`));
  child.unref();
}

async function waitFor(url) {
  for (let i = 0; i < 120 && !shuttingDown; i++) {
    try {
      const r = await fetch(url);
      if (r.ok) return true;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  return false;
}

const ui = `http://${HOST}:${webPort}`;
if (await waitFor(`http://${HOST}:${apiPort}/api/v1/health`)) {
  log("launcher", `API healthy at http://${HOST}:${apiPort} · UI at ${ui} · Ctrl+C to stop`);
  if (process.argv.includes("--open") && (await waitFor(`${ui}/projects`))) openBrowser(`${ui}/projects`);
}
