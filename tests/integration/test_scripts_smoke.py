"""Smoke-run the benchmark scripts on tiny inputs so they cannot silently rot."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_engine_benchmark_runs() -> None:
    out = _load("benchmark").run_one(2_000, 2)
    assert out["rows_imported"] == 2_000 and out["exact"] is True
    assert isinstance(out["peak_rss_mib"], float) and out["peak_rss_mib"] > 0


def test_api_benchmark_runs() -> None:
    _load("benchmark")
    out = _load("benchmark_api").run_one(2_000)
    assert out["import_state"] == "succeeded" and out["rows_imported"] == 2_000
