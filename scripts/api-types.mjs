#!/usr/bin/env node
// Generate (write) or verify (check) the committed OpenAPI document and TS types.
//   node scripts/api-types.mjs write   -> regenerate apps/web/src/lib/api/{openapi.json,schema.d.ts}
//   node scripts/api-types.mjs check   -> fail if committed files differ from a fresh export
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, copyFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const root = resolve(fileURLToPath(new URL("..", import.meta.url)));
const apiDir = join(root, "apps", "web", "src", "lib", "api");
const mode = process.argv[2] ?? "check";

function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { cwd: root, stdio: "inherit", shell: false, ...opts });
  if (r.status !== 0) {
    console.error(`command failed: ${cmd} ${args.join(" ")}`);
    process.exit(r.status ?? 1);
  }
}

const tmp = mkdtempSync(join(tmpdir(), "axiom-types-"));
try {
  const specOut = join(tmp, "openapi.json");
  const typesOut = join(tmp, "schema.d.ts");
  run("uv", ["run", "python", "scripts/export_openapi.py", specOut]);
  // Resolve the CLI's JS entry and run it with node (no shell: paths may contain spaces).
  const webRequire = createRequire(join(root, "apps", "web", "package.json"));
  const pkgPath = webRequire.resolve("openapi-typescript/package.json");
  const pkg = JSON.parse(readFileSync(pkgPath, "utf8"));
  const binRel = typeof pkg.bin === "string" ? pkg.bin : pkg.bin["openapi-typescript"];
  run(process.execPath, [join(dirname(pkgPath), binRel), specOut, "-o", typesOut], { shell: false });
  const norm = (p) => readFileSync(p, "utf8").replace(/\r\n/g, "\n");
  if (mode === "write") {
    copyFileSync(specOut, join(apiDir, "openapi.json"));
    copyFileSync(typesOut, join(apiDir, "schema.d.ts"));
    console.log("API types regenerated.");
  } else {
    const drift = [];
    for (const [fresh, committed] of [[specOut, "openapi.json"], [typesOut, "schema.d.ts"]]) {
      let current = "";
      try { current = norm(join(apiDir, committed)); } catch { /* missing */ }
      if (current !== norm(fresh)) drift.push(committed);
    }
    if (drift.length) {
      console.error(`API type drift detected in: ${drift.join(", ")}. Run \`pnpm gen:types\` and commit.`);
      process.exit(1);
    }
    console.log("API types are in sync with the backend schema.");
  }
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
