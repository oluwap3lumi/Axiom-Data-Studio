"""Install and use a release archive the way a user would, in a throwaway folder.

    uv run python scripts/release_smoke.py dist/axiom-data-studio-0.1.0.zip

Checks: file hashes; first start (creates the environment); UI and API through the UI's
proxy; import and profile of a CSV file; backup, verify and restore with the installed
tools; restart on the restored data. Uses ports 8022/3022 and never touches real data.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

API, WEB = 8022, 3022
BASE = f"http://127.0.0.1:{WEB}"
CSV = b"region,amount\nnorth,10\nsouth,20\nnorth,30\n"
WIN = os.name == "nt"


def http(path: str, body: Any = None, *, raw: bytes | None = None, name: str = "") -> Any:
    headers = {"origin": BASE, "x-axiom-csrf": "1", "content-type": "application/json"}
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    if raw is not None:
        headers |= {"content-type": "application/octet-stream", "x-axiom-filename": name}
    req = urllib.request.Request(BASE + path, data=data, headers=headers)  # noqa: S310
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
        text = r.read().decode()
    return json.loads(text) if path.startswith("/api/") else text


def wait_job(job_id: str) -> dict[str, Any]:
    for _ in range(120):
        job: dict[str, Any] = http(f"/api/axiom/jobs/{job_id}")
        if job["state"] in ("succeeded", "failed", "cancelled"):
            assert job["state"] == "succeeded", job
            return job
        time.sleep(0.5)
    raise AssertionError("job did not finish")


@contextmanager
def running(root: Path, home: Path) -> Any:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AXIOM_", "VIRTUAL_ENV"))}
    env |= {"AXIOM_HOME": str(home), "AXIOM_API_PORT": str(API), "AXIOM_WEB_PORT": str(WEB)}
    log = home.parent / f"{home.name}.log"
    started = time.monotonic()
    with log.open("wb") as fh:
        proc = subprocess.Popen(  # noqa: S603
            ["node", str(root / "launcher" / "axiom.mjs")],  # noqa: S607
            cwd=home.parent,
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0,
        )
        try:
            while True:
                if proc.poll() is not None or time.monotonic() - started > 300:
                    raise AssertionError(f"launcher did not start:\n{log.read_text('utf-8')}")
                try:
                    if http("/api/axiom/health"):
                        break
                except (urllib.error.URLError, ConnectionError, TimeoutError):
                    time.sleep(0.5)
            print(f"started in {time.monotonic() - started:.1f} s")
            yield
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.CTRL_BREAK_EVENT if WIN else signal.SIGTERM)
            code = proc.wait(timeout=40)
    text = log.read_text("utf-8", errors="replace")
    assert "All services stopped." in text and code == 0, text[-3000:]


def main() -> int:
    archive = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="axiom release ", ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        with zipfile.ZipFile(archive) as z:
            z.extractall(base)
        (root,) = [p for p in base.iterdir() if p.is_dir()]
        manifest = json.loads((root / "release.json").read_text("utf-8"))
        for rel, digest in manifest["files"].items():
            assert hashlib.sha256((root / rel).read_bytes()).hexdigest() == digest, rel
        print(f"{len(manifest['files'])} files match release.json")

        home, restored = base / "home", base / "restored"
        with running(root, home):
            assert "Axiom" in http("/projects")
            pid = http("/api/axiom/projects", {"name": "Smoke"})["id"]
            up = http(f"/api/axiom/projects/{pid}/uploads", raw=CSV, name="sales.csv")
            ins = up["inspection"]
            options = {
                "format": "csv",
                "dialect": ins["dialect"],
                "columns": [
                    {
                        "source_index": c["index"],
                        "name": c["suggested_name"],
                        "logical_type": c["suggested_type"],
                    }
                    for c in ins["columns"]
                ],
            }
            job = http(
                f"/api/axiom/projects/{pid}/datasets/import",
                {"upload_id": up["id"], "dataset_name": "sales", "options": options},
            )
            dataset = http(f"/api/axiom/datasets/{wait_job(job['id'])['result']['dataset_id']}")
            version = dataset["latest_version"]["id"]
            job = http(
                f"/api/axiom/dataset-versions/{version}/analysis-runs",
                {"method_id": "desc.summary", "config": {"variables": [{"column": "amount"}]}},
            )
            result = wait_job(job["id"])["result"]["analysis_result_id"]
            before = http(f"/api/axiom/analysis-results/{result}")
            assert http("/api/axiom/copilot/status")["enabled"] is False
        bin_dir = root / ".venv" / ("Scripts" if WIN else "bin")
        admin = str(bin_dir / "axiom-admin")
        backup = str(base / "backup.zip")
        # The backup creates the signing key if nothing has been signed yet; read it after.
        subprocess.run(  # noqa: S603
            [admin, "backup", backup, "--home", str(home)], check=True, stdout=subprocess.DEVNULL
        )
        key = json.loads(
            subprocess.run(  # noqa: S603
                [admin, "signing-key", "--home", str(home)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )["public_key"]
        for args in (
            ["verify", backup, "--home", str(home), "--require-signature"],
            ["restore", backup, "--home", str(restored), "--public-key", key],
        ):
            subprocess.run([admin, *args], check=True, stdout=subprocess.DEVNULL)  # noqa: S603
        with running(root, restored):
            assert http(f"/api/axiom/analysis-results/{result}")["envelope"] == before["envelope"]
    print("release smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
