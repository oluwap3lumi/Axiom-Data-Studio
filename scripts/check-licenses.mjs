#!/usr/bin/env node
// Third-party license policy check (Python + JavaScript dependency trees).
// Fails on unknown licenses or strong copyleft unless an explicit, documented exception
// applies. See THIRD_PARTY_NOTICES.md for the rationale of each exception.
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { join } from "node:path";

const root = fileURLToPath(new URL("..", import.meta.url));

const PERMISSIVE = [
  /\bMIT\b/i, /\bBSD\b/i, /Apache/i, /\bISC\b/i, /0BSD/, /Python Software Foundation/i,
  /\bPSF-2\.0\b/, /Unlicense/i, /CC0-1\.0/, /BlueOak-1\.0\.0/, /Python-2\.0/, /DFSG approved/i,
];
// Weak copyleft / attribution licenses acceptable for unmodified dependencies.
const NOTED = [/MPL-2\.0|Mozilla Public License 2\.0/i, /CC-BY-4\.0/];
// Explicit package-level exceptions (documented in THIRD_PARTY_NOTICES.md).
const EXCEPTIONS = [
  { pkg: /^@img\/sharp-/, license: /LGPL-3\.0/, why: "optional Next.js image dependency bundling libvips; not used by Axiom, not committed" },
];

function run(cmd, args, cwd = root) {
  const r = spawnSync(cmd, args, { cwd, encoding: "utf8", shell: false, maxBuffer: 64 * 1024 * 1024 });
  if (r.status !== 0) {
    console.error(`command failed: ${cmd} ${args.join(" ")}\n${r.stderr}`);
    process.exit(2);
  }
  return r.stdout;
}

function pnpm(args, cwd) {
  const exec = process.env.npm_execpath;
  if (!exec) {
    console.error("Run via pnpm (pnpm check:licenses).");
    process.exit(2);
  }
  return /\.(c|m)?js$/.test(exec) ? run(process.execPath, [exec, ...args], cwd) : run(exec, args, cwd);
}

const findings = [];
function classify(ecosystem, name, version, license) {
  if (EXCEPTIONS.some((e) => e.pkg.test(name) && e.license.test(license))) return "exception";
  if (/AGPL|\bGPL\b|GPL-[23]|LGPL|SSPL|BUSL|Commons Clause/i.test(license)) {
    findings.push(`${ecosystem}: ${name}@${version} uses ${license}`);
    return "denied";
  }
  if (PERMISSIVE.some((r) => r.test(license))) return "permissive";
  if (NOTED.some((r) => r.test(license))) return "noted";
  findings.push(`${ecosystem}: ${name}@${version} has an unrecognised license (${license || "UNKNOWN"})`);
  return "unknown";
}

const counts = {};
const py = JSON.parse(run("uv", ["run", "--locked", "python", "scripts/python_licenses.py"]));
for (const d of py) {
  const c = classify("python", d.name, d.version, d.license);
  counts[c] = (counts[c] ?? 0) + 1;
}
const js = JSON.parse(pnpm(["licenses", "list", "--json"], join(root, "apps", "web")));
for (const [license, pkgs] of Object.entries(js)) {
  for (const p of pkgs) {
    const c = classify("npm", p.name, (p.versions ?? []).join("/"), license);
    counts[c] = (counts[c] ?? 0) + 1;
  }
}
console.log(`license check: ${JSON.stringify(counts)} (python ${py.length}, npm ${Object.values(js).flat().length})`);
if (findings.length) {
  console.error("License policy violations:\n  " + findings.join("\n  "));
  process.exit(1);
}
console.log("License policy: OK");
