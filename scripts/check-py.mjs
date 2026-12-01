#!/usr/bin/env node
// Run every Python gate in order; stop at the first failure (no silent skips).
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
const root = fileURLToPath(new URL("..", import.meta.url));
const steps = [
  ["uv", ["run", "--locked", "ruff", "check", "."]],
  ["uv", ["run", "--locked", "ruff", "format", "--check", "."]],
  ["uv", ["run", "--locked", "mypy"]],
  ["uv", ["run", "--locked", "pytest"]],
];
for (const [cmd, args] of steps) {
  console.log(`\n> ${cmd} ${args.join(" ")}`);
  const r = spawnSync(cmd, args, { cwd: root, stdio: "inherit" });
  if (r.status !== 0) process.exit(r.status ?? 1);
}
