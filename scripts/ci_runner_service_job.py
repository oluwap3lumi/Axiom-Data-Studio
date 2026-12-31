"""CI only (ADR-026): one real import job through the systemd runner service.

Run as the pool's user with the pool's AXIOM_HOME (local mode). Uploads a CSV and starts
an import through the API (in-process), waits for the *service's* runner to execute it,
then checks what the job recorded: process isolation, Landlock + seccomp, cgroup limits.
Exit code 1 with the job's record on any mismatch.
"""

from __future__ import annotations

import json
import sys
import time

from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.security import ensure_service_token
from axiom_api.settings import Settings

V1 = "/api/v1"
CSV = b"region,amount\nnorth,10\nsouth,20\neast,30\n"


def main() -> int:
    settings = Settings.from_env()
    token = ensure_service_token(settings)
    with TestClient(
        create_app(settings),
        base_url="http://127.0.0.1",  # an allowed host in local mode
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        created = c.post(f"{V1}/projects", json={"name": "Runner service"})
        if created.status_code != 201:
            print(f"creating a project failed: {created.status_code} {created.text}")
            return 1
        project = created.json()
        up = c.post(
            f"{V1}/projects/{project['id']}/uploads",
            content=CSV,
            headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": "s.csv"},
        ).json()
        ins = up["inspection"]
        columns = [
            {
                "source_index": col["index"],
                "name": col["suggested_name"],
                "logical_type": col["suggested_type"],
            }
            for col in ins["columns"]
        ]
        job = c.post(
            f"{V1}/projects/{project['id']}/datasets/import",
            json={
                "upload_id": up["id"],
                "dataset_name": "service",
                "options": {"format": "csv", "dialect": ins["dialect"], "columns": columns},
            },
        ).json()
        deadline = time.monotonic() + 180
        while True:
            done = c.get(f"{V1}/jobs/{job['id']}").json()
            if done["state"] not in ("queued", "running") or time.monotonic() > deadline:
                break
            time.sleep(1)
        usage = c.get(f"{V1}/runs/{done['run_id']}").json()["resource_usage"]
    print(json.dumps({"state": done["state"], "usage": usage}, indent=2))
    sandbox = usage.get("sandbox", {})
    limits = usage.get("cgroup", {}).get("limits", {})
    problems = [
        what
        for what, ok in (
            ("job succeeded", done["state"] == "succeeded"),
            ("process isolation", usage.get("isolation") == "process"),
            ("landlock", str(sandbox.get("mechanism", "")).startswith("landlock")),
            ("seccomp", "seccomp" in str(sandbox.get("system_calls", {}).get("mechanism"))),
            ("memory.max", "memory.max" in limits),
            ("pids.max", "pids.max" in limits),
            ("cpu.max", "cpu.max" in limits),
        )
        if not ok
    ]
    if problems:
        print("FAILED: " + ", ".join(problems), file=sys.stderr)
        return 1
    print("runner service job: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
