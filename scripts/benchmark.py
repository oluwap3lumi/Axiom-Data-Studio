"""Benchmark CSV import + exact basic profile on deterministic synthetic data.

Usage: uv run python scripts/benchmark.py --rows 100000 [--rows 1000000] [--threads 4]

Reports machine info, elapsed seconds per phase and the process peak memory (Windows:
PeakWorkingSetSize; POSIX: ru_maxrss). Each size runs in a fresh subprocess so peak
memory is not contaminated by a previous run.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples" / "synthetic"))


def peak_rss_bytes() -> int:
    if sys.platform == "win32":

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        c = Counters()
        c.cb = ctypes.sizeof(Counters)
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        k32.GetCurrentProcess.restype = (
            ctypes.c_void_p
        )  # 64-bit pseudo-handle; default int truncates
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(Counters),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return int(c.PeakWorkingSetSize)
    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss if sys.platform == "darwin" else rss * 1024)


def run_one(rows: int, threads: int) -> dict[str, object]:
    from commercial import generate_orders

    from axiom_engine.contracts.ingestion import ColumnSpec, CsvDialect, ImportOptions
    from axiom_engine.contracts.profile import ProfileConfig
    from axiom_engine.execution.context import ExecutionContext, ResourceLimits
    from axiom_engine.ingestion.csv import import_csv, inspect_csv
    from axiom_engine.profiling.basic import profile_parquet

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = generate_orders(work / "orders.csv", rows, seed=42)
        ctx = ExecutionContext(work / "ctx", ResourceLimits(threads=threads))
        t0 = time.perf_counter()
        ins = inspect_csv(src, CsvDialect(), ctx)
        cols = [
            ColumnSpec(
                source_index=c.index,
                name=c.suggested_name,
                logical_type=c.suggested_type,
                precision=c.precision,
                scale=c.scale,
            )
            for c in ins.columns
        ]
        t1 = time.perf_counter()
        outcome, pq, _ = import_csv(
            src, ImportOptions(dialect=ins.dialect, columns=cols), work / "out", ctx
        )
        t2 = time.perf_counter()
        env = profile_parquet(
            pq,
            outcome.dataset_schema,
            ProfileConfig(),
            ctx,
            dataset_version_id=None,
            artifact_digest="bench",
        )
        t3 = time.perf_counter()
        return {
            "rows": rows,
            "columns": len(cols),
            "csv_bytes": src.stat().st_size,
            "rows_imported": outcome.row_count,
            "rejected": outcome.rejected_line_count,
            "profiled_rows": env.result.row_count,
            "exact": env.population.exact,
            "inspect_s": round(t1 - t0, 3),
            "import_s": round(t2 - t1, 3),
            "profile_s": round(t3 - t2, 3),
            "import_plus_profile_s": round(t3 - t1, 3),
            "peak_rss_mib": round(peak_rss_bytes() / 2**20, 1),
            "duckdb_threads": threads,
        }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--rows", type=int, action="append")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()
    sizes = args.rows or [100_000]
    if args.child:
        print(json.dumps(run_one(sizes[0], args.threads)))
        return
    print(
        json.dumps(
            {
                "machine": platform.platform(),
                "cpu": platform.processor(),
                "logical_cpus": os.cpu_count(),
                "python": platform.python_version(),
            }
        )
    )
    for n in sizes:
        out = subprocess.run(  # noqa: S603
            [sys.executable, __file__, "--child", "--rows", str(n), "--threads", str(args.threads)],
            capture_output=True,
            text=True,
            check=True,
        )
        print(out.stdout.strip())


if __name__ == "__main__":
    main()
