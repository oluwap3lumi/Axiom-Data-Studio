"""End-to-end benchmark through the API and runner (in-process ASGI client, no network).

Usage: uv run python scripts/benchmark_api.py --rows 100000 --rows 1000000

Phases: upload (stream + hash + inspect + commit), import job (validate every row +
snapshot), profile job (exact). Each size runs in a fresh subprocess and a throwaway
workspace; reports elapsed seconds and process peak working set.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples" / "synthetic"))
sys.path.insert(0, str(ROOT / "scripts"))


def run_one(rows: int) -> dict[str, object]:
    from benchmark import peak_rss_bytes
    from commercial import generate_orders
    from fastapi.testclient import TestClient

    from axiom_api.main import create_app
    from axiom_api.settings import Settings
    from axiom_api.state import AppState
    from axiom_runner.worker import Runner

    token = "bench-" + "0" * 40
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = generate_orders(work / "orders.csv", rows, seed=42)
        settings = Settings(
            home=work / "home",
            allowed_hosts=("testserver",),
            service_token=token,
            max_upload_bytes=200 * 1024 * 1024,
        )
        state = AppState.build(settings)
        runner = Runner(state)
        with TestClient(
            create_app(settings, state), headers={"Authorization": f"Bearer {token}"}
        ) as c:
            pid = c.post("/api/v1/projects", json={"name": "bench"}).json()["id"]
            t0 = time.perf_counter()
            up = c.post(
                f"/api/v1/projects/{pid}/uploads",
                content=src.read_bytes(),
                headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": src.name},
            ).json()
            t1 = time.perf_counter()
            ins = up["inspection"]
            body = {
                "upload_id": up["id"],
                "dataset_name": "orders",
                "options": {
                    "format": "csv",
                    "dialect": ins["dialect"],
                    "columns": [
                        {
                            "source_index": col["index"],
                            "name": col["suggested_name"],
                            "logical_type": col["suggested_type"],
                        }
                        for col in ins["columns"]
                    ],
                },
            }
            job = c.post(f"/api/v1/projects/{pid}/datasets/import", json=body).json()
            runner.run_once()  # import
            t2 = time.perf_counter()
            runner.run_once()  # chained profile
            t3 = time.perf_counter()
            done = c.get(f"/api/v1/jobs/{job['id']}").json()
            vid = done["result"]["dataset_version_id"]
            prof = c.get(f"/api/v1/dataset-versions/{vid}/profile").json()["envelope"]
        state.engine.dispose()
        return {
            "rows": rows,
            "csv_bytes": src.stat().st_size,
            "import_state": done["state"],
            "rows_imported": done["result"]["row_count"],
            "profile_exact": prof["population"]["exact"],
            "upload_inspect_s": round(t1 - t0, 3),
            "import_job_s": round(t2 - t1, 3),
            "profile_job_s": round(t3 - t2, 3),
            "end_to_end_s": round(t3 - t0, 3),
            "peak_rss_mib": round(peak_rss_bytes() / 2**20, 1),
        }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--rows", type=int, action="append")
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()
    sizes = args.rows or [100_000]
    if args.child:
        print(json.dumps(run_one(sizes[0])))
        return
    for n in sizes:
        out = subprocess.run(  # noqa: S603
            [sys.executable, __file__, "--child", "--rows", str(n)],
            capture_output=True,
            text=True,
            check=True,
        )
        print(out.stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    main()
