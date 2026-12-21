"""Build the release archive ``dist/axiom-data-studio-<version>.zip``.

    uv run python scripts/release.py                # committed tree only
    uv run python scripts/release.py --allow-dirty  # marked as dirty in release.json

The archive holds Axiom's wheels, hash-locked Python requirements, the built UI with the few
Node packages it needs, the launcher and the documentation. It contains no user data and no
Python packages; those are downloaded on first start and checked against the hashes. File
order, timestamps and permissions in the archive are fixed. Nothing is published.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web"
STAGE = ROOT / "build" / "release"
DIST = ROOT / "dist"
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
DOC_FILES = ("LICENSE", "THIRD_PARTY_NOTICES.md", "CHANGELOG.md", ".env.example")
# Optional native image library (LGPL parts, platform-specific). The UI has no images to
# optimise, so neither it nor its helpers are needed or redistributed.
EXCLUDED = ("sharp", "@img", "semver", "detect-libc")
LICENSE_NAME = re.compile(r"^(licen[sc]e|copying|notice)", re.IGNORECASE)


def run(*cmd: str, env: dict[str, str] | None = None, capture: bool = False) -> str:
    exe = shutil.which(cmd[0])
    if exe is None:
        raise SystemExit(f"'{cmd[0]}' was not found on PATH.")
    res = subprocess.run(  # noqa: S603 - fixed commands
        [exe, *cmd[1:]],
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        check=False,
        stdout=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise SystemExit(f"Command failed ({res.returncode}): {' '.join(cmd)}")
    return res.stdout or ""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def python_parts(out: Path) -> None:
    run("uv", "build", "--all-packages", "--wheel", "-o", str(out / "wheels"))
    (out / "wheels" / ".gitignore").unlink(missing_ok=True)
    text = run(
        *("uv", "export", "--locked", "--no-dev", "--no-emit-workspace", "--no-header"),
        capture=True,
    )
    (out / "requirements.txt").write_text(text, encoding="utf-8", newline="\n")


def web_parts(out: Path, commit: str) -> None:
    """Copy Next's standalone output with a flat ``node_modules`` (zip files and Windows do
    not carry pnpm's symlinks)."""
    shutil.rmtree(WEB / ".next", ignore_errors=True)
    run("corepack", "pnpm", "build", env={"AXIOM_RELEASE": commit})
    server = WEB / ".next" / "standalone"
    app = out / "web"
    shutil.copytree(
        server / "apps" / "web", app, ignore=shutil.ignore_patterns("node_modules", ".env*")
    )
    shutil.copytree(WEB / ".next" / "static", app / ".next" / "static")
    if (WEB / "public").is_dir():
        shutil.copytree(WEB / "public", app / "public")
    versions: dict[str, str] = {}
    for store in sorted((server / "node_modules" / ".pnpm").glob("*/node_modules")):
        packages = [
            p
            for d in sorted(store.iterdir())
            for p in (sorted(d.iterdir()) if d.name.startswith("@") else [d])
        ]
        for pkg in packages:
            name = pkg.relative_to(store).as_posix()
            if pkg.is_symlink() or not (pkg / "package.json").is_file():
                continue  # a link to a package that has its own store entry
            if name.split("/")[0] in EXCLUDED:
                continue
            version = json.loads((pkg / "package.json").read_text(encoding="utf-8"))["version"]
            if versions.setdefault(name, version) != version:
                raise SystemExit(
                    f"Two versions of {name} are needed; the flat layout cannot hold them."
                )
            shutil.copytree(pkg, app / "node_modules" / name, dirs_exist_ok=True)
    if "next" not in versions:
        raise SystemExit("The standalone build does not contain Next.js.")


def local_paths(path: Path) -> list[bytes]:
    """The ways a local folder can be spelled in built files."""
    text = str(path)
    spellings = {text, path.as_posix(), json.dumps(text)[1:-1], json.dumps(json.dumps(text))[3:-3]}
    return sorted((s.encode() for s in spellings), key=len, reverse=True)


def remove_local_paths(out: Path) -> None:
    """Next records its build folder in two files. Replace it, then make sure that no file
    names the build or home folder (privacy, and identical archives on every machine)."""
    for f in (out / "web" / "server.js", out / "web" / ".next" / "required-server-files.json"):
        data = f.read_bytes()
        for spelling in local_paths(ROOT):
            data = data.replace(spelling, b"/axiom")
        f.write_bytes(data.replace(b"/axiom\\\\", b"/axiom/"))
    needles = [n.lower() for d in (ROOT, Path.home()) for n in local_paths(d)]
    for f in out.rglob("*"):
        if f.is_file() and any(n in f.read_bytes().lower() for n in needles):
            raise SystemExit(f"{f.relative_to(out)} contains a local folder name.")


def web_licenses(out: Path) -> None:
    """Licence texts of every production npm package (the UI bundles contain their code)."""
    listing = json.loads(
        run(
            "corepack",
            "pnpm",
            "--filter",
            "@axiom/web",
            "licenses",
            "list",
            "--prod",
            "--json",
            capture=True,
        )
    )
    parts: dict[str, str] = {}
    for license_name, packages in listing.items():
        for p in packages:
            if p["name"].split("/")[0] in EXCLUDED:
                continue
            folder = Path(p["paths"][0])
            texts = [
                f.read_text(encoding="utf-8", errors="replace").strip()
                for f in sorted(folder.iterdir())
                if f.is_file() and LICENSE_NAME.match(f.name)
            ]
            body = (
                "\n\n".join(texts) or f"(No licence file in the package. Declared: {license_name})"
            )
            title = f"{p['name']} {', '.join(p['versions'])} - {license_name}"
            parts[title] = f"{'=' * 80}\n{title}\n{'=' * 80}\n\n{body}\n"
    (out / "THIRD_PARTY_LICENSES_WEB.txt").write_text(
        "\n".join(parts[k] for k in sorted(parts)), encoding="utf-8", newline="\n"
    )


def launcher_and_docs(out: Path) -> None:
    (out / "launcher").mkdir()
    shutil.copy(ROOT / "scripts" / "dev.mjs", out / "launcher" / "axiom.mjs")
    (out / "axiom.cmd").write_text(
        '@echo off\nnode "%~dp0launcher\\axiom.mjs" --open %*\nif errorlevel 1 pause\n',
        encoding="ascii",
        newline="\r\n",
    )
    (out / "axiom.sh").write_text(
        '#!/bin/sh\nexec node "$(dirname "$0")/launcher/axiom.mjs" --open "$@"\n',
        encoding="ascii",
        newline="\n",
    )
    for name in DOC_FILES:
        shutil.copy(ROOT / name, out / name)
    guide = (ROOT / "docs" / "INSTALL.md").read_text(encoding="utf-8")
    guide = guide.replace("](WALKTHROUGHS.md)", "](docs/WALKTHROUGHS.md)")  # one folder higher
    (out / "README.md").write_text(guide, encoding="utf-8", newline="\n")
    # The synthetic file that docs/WALKTHROUGHS.md uses.
    demo = ROOT / "examples" / "synthetic" / "commercial.py"
    run("uv", "run", "python", str(demo), "--out", str(out / "examples"), "--rows", "1000")
    # Tracked documents only, so nothing untracked can slip into a release.
    for rel in run("git", "ls-files", "docs", capture=True).split():
        if (ROOT / rel).is_file():
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, out / rel)


def write_zip(out: Path, target: Path, folder: str) -> None:
    files = sorted(p for p in out.rglob("*") if p.is_file())
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in files:
            info = zipfile.ZipInfo(f"{folder}/{f.relative_to(out).as_posix()}", ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (0o755 if f.suffix == ".sh" else 0o644) << 16
            z.writestr(info, f.read_bytes())


def main() -> int:
    ap = argparse.ArgumentParser(description="Build the Axiom release archive")
    ap.add_argument("--allow-dirty", action="store_true", help="build with uncommitted changes")
    args = ap.parse_args()
    dirty = bool(run("git", "status", "--porcelain", capture=True).strip())
    if dirty and not args.allow_dirty:
        sys.stderr.write("There are uncommitted changes. Commit them or pass --allow-dirty.\n")
        return 1
    commit = run("git", "rev-parse", "HEAD", capture=True).strip()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    folder = f"axiom-data-studio-{version}"
    shutil.rmtree(STAGE, ignore_errors=True)
    out = STAGE / folder
    out.mkdir(parents=True)
    python_parts(out)
    web_parts(out, commit)
    web_licenses(out)
    launcher_and_docs(out)
    remove_local_paths(out)
    files = {
        p.relative_to(out).as_posix(): sha256(p) for p in sorted(out.rglob("*")) if p.is_file()
    }
    manifest = {
        "name": "axiom-data-studio",
        "version": version,
        "commit": commit,
        "dirty": dirty,
        "python": "3.11",
        "files": files,
    }
    (out / "release.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    DIST.mkdir(exist_ok=True)
    target = DIST / f"{folder}.zip"
    write_zip(out, target, folder)
    digest = sha256(target)
    (DIST / f"{folder}.zip.sha256").write_text(
        f"{digest}  {target.name}\n", encoding="ascii", newline="\n"
    )
    print(f"{target.relative_to(ROOT)}  {target.stat().st_size / 1e6:.1f} MB  {len(files)} files")
    print(f"sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
