# ADR-012: Release packaging and launcher

- Status: accepted (P7.4, 2026-12-21)

## Context

Build.md P7.4 asks for a reproducible release, an optional desktop launcher and documented installation. Axiom has Python services, a Node.js server for the UI and many large scientific packages with a different build for each platform.

## Decisions

1. **One archive for all platforms.** The zip holds Axiom's own wheels, the built UI, a launcher and the documentation. It does not hold the third-party Python packages.
2. **Python packages are downloaded on first start**, at exact versions and checked against SHA-256 hashes exported from `uv.lock`. This keeps the archive at a few megabytes and avoids redistributing other projects' binaries. The first start therefore needs the internet; later starts do not.
3. **uv and Node.js are prerequisites.** Bundling them would need one archive per platform and a process for shipping their security updates.
4. **The launcher is the development launcher.** `scripts/dev.mjs` switches to release mode when `release.json` is beside it, so start, health check and shutdown behave the same in both. `axiom.cmd` and `axiom.sh` start it and open the browser.
5. **Data lives outside the program folder**, in the user's application-data folder. Replacing the program cannot delete data.
6. **No image library.** Next.js optionally includes `sharp`, which has LGPL parts. The UI does not need it, so image optimisation is off and `sharp` is left out.
7. **Traceable contents.** `release.json` records the commit, whether the tree had uncommitted changes, and the SHA-256 of every file. The build stops if a file contains the builder's local folder names.
8. **No native desktop build.** Tauri needs a Rust toolchain, code signing and a way to bundle Python and Node.js. Build.md marks it optional; the launcher covers starting Axiom with a double click.

## Reproducibility

Dependencies are locked, and file order, dates and permissions in the archive are fixed. Two builds of the same source on the same Windows machine gave the same 1,657 files and a manifest. All but four files were identical. The archives themselves are therefore **not** byte-identical. The four hold random keys that Next.js creates in every build, for draft mode and server actions; Axiom uses neither. The manifest, `release.json`, differs because it lists their hashes. We did not replace the keys with fixed values, because that would turn them into publicly known ones. Builds on different operating systems have not been compared.

## Consequences

- Nothing is published or signed. The checksum detects a damaged download, but does not prove who built the archive.
- CI builds the archive on Linux and Windows and runs it: install, import, analysis, backup, restore and restart. macOS is not tested.
