#!/usr/bin/env node
// Run a script in the web workspace with the *same* pnpm that invoked us (npm_execpath),
// so root commands work whether pnpm is global or provided by corepack.
//   node scripts/web.mjs <script> [...args]
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const [script, ...rest] = process.argv.slice(2);
if (!script) {
  console.error("usage: node scripts/web.mjs <script>");
  process.exit(2);
}
const execPath = process.env.npm_execpath;
if (!execPath) {
  console.error("Run this through pnpm (e.g. `pnpm lint`), or `corepack pnpm lint`.");
  process.exit(2);
}
const isJs = /\.(c|m)?js$/.test(execPath);
const [cmd, args] = isJs
  ? [process.execPath, [execPath, "--filter", "@axiom/web", "run", script, ...rest]]
  : [execPath, ["--filter", "@axiom/web", "run", script, ...rest]];
const r = spawnSync(cmd, args, { cwd: root, stdio: "inherit", shell: false });
process.exit(r.status ?? 1);
