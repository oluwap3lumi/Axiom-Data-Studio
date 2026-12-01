from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

import pytest

from axiom_engine.contracts.ingestion import ColumnSpec, CsvDialect, ImportOptions
from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.contracts.quality import QualityConfig, QualityRule
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.csv import import_csv, inspect_csv
from axiom_engine.profiling.basic import profile_parquet
from axiom_engine.profiling.scatter import scatter_points
from axiom_engine.quality.basic import check_quality
from axiom_engine.reporting.exports import profile_csv, profile_html, quality_csv, safe_cell
from tests.conftest import FIXTURES

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples" / "synthetic"))
from commercial import generate_orders


def _import(src: Path, tmp: Path) -> tuple[Path, DatasetSchema, ExecutionContext]:
    ctx = ExecutionContext(tmp / "ctx")
    ins = inspect_csv(src, CsvDialect(), ctx)
    cols = [
        ColumnSpec(source_index=c.index, name=c.suggested_name, logical_type=c.suggested_type)
        for c in ins.columns
    ]
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp / "o", ctx
    )
    return pq, outcome.dataset_schema, ctx


@pytest.fixture(scope="module")
def large(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, DatasetSchema, ExecutionContext]:
    tmp = tmp_path_factory.mktemp("large")
    return _import(generate_orders(tmp / "orders.csv", 20_000, seed=42), tmp)


def _profile(snap: tuple[Path, DatasetSchema, ExecutionContext], cfg: ProfileConfig):  # type: ignore[no-untyped-def]
    pq, schema, ctx = snap
    return profile_parquet(pq, schema, cfg, ctx, dataset_version_id=None, artifact_digest="x")


def test_sampled_profile_metadata_and_determinism(large) -> None:  # type: ignore[no-untyped-def]
    cfg = ProfileConfig(mode="sample", sample_size=5_000, seed=7)
    a, b = _profile(large, cfg), _profile(large, cfg)
    assert a.population.exact is False
    assert (a.population.n_total, a.population.n_used, a.population.sample_seed) == (
        20_000,
        5_000,
        7,
    )
    assert "reservoir" in (a.population.sampling_method or "")
    assert a.result.row_count == 20_000 and a.result.profiled_row_count == 5_000
    assert a.result.model_dump() == b.result.model_dump()  # same seed -> identical results
    other = _profile(large, ProfileConfig(mode="sample", sample_size=5_000, seed=8))
    amount = lambda env: next(c for c in env.result.columns if c.name == "amount").numeric.mean  # noqa: E731
    assert amount(other) != amount(a)  # a different seed draws a different sample
    assert "sample" in a.limitations[0] and "20,000" in a.limitations[0]


def test_sample_not_needed_falls_back_to_exact(large) -> None:  # type: ignore[no-untyped-def]
    env = _profile(large, ProfileConfig(mode="sample", sample_size=50_000))
    assert env.population.exact is True and env.result.profiled_row_count == 20_000
    assert any(w.code == "sample_not_needed" for w in env.warnings)


def test_scatter_exact_and_sampled(large, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    pq, schema, ctx = large
    s1 = scatter_points(pq, schema, "quantity", "amount", ctx, max_points=1000, seed=1)
    s2 = scatter_points(pq, schema, "quantity", "amount", ctx, max_points=1000, seed=1)
    assert s1.n_pairs == 20_000 and len(s1.points) == 1000 and s1.sampled
    assert s1.points == s2.points
    golden = _import(FIXTURES / "orders_golden.csv", tmp_path)
    exact = scatter_points(golden[0], golden[1], "amount", "quantity", golden[2])
    assert exact.n_pairs == 6 and not exact.sampled and len(exact.points) == 6
    for bad in (("region", "amount"), ("nope", "amount")):
        with pytest.raises(EngineError):
            scatter_points(golden[0], golden[1], *bad, golden[2])


@pytest.mark.parametrize(
    ("value", "numeric_text", "expected"),
    [
        ('=HYPERLINK("http://x")', False, '\'=HYPERLINK("http://x")'),
        ("+1+1", False, "'+1+1"),
        ("-2+3", False, "'-2+3"),
        ("@SUM(A1)", False, "'@SUM(A1)"),
        ("\tcmd", False, "'\tcmd"),
        ("-3.50", True, "-3.50"),  # exact decimal in a numeric column stays numeric
        ("-3.50", False, "'-3.50"),  # same text in a text column is neutralised
        (-3.5, False, -3.5),
        ("North", False, "North"),
        (None, False, ""),
    ],
)
def test_csv_formula_injection_escaping(
    value: object, numeric_text: bool, expected: object
) -> None:
    assert safe_cell(value, numeric_text=numeric_text) == expected


def test_exports_from_envelopes(tmp_path: Path) -> None:
    src = tmp_path / "evil.csv"
    src.write_text(
        'name,score\n"=1+1",5\n"=1+1",-2\n"<script>alert(1)</script>",3\n', encoding="utf-8"
    )
    pq, schema, ctx = _import(src, tmp_path)
    env = profile_parquet(
        pq, schema, ProfileConfig(), ctx, dataset_version_id=None, artifact_digest="x"
    )
    rows = list(csv.DictReader(io.StringIO(profile_csv(env))))
    score = next(r for r in rows if r["column"] == "score")
    assert score["min"] == "-2" and score["max"] == "5"  # numbers are never altered
    name = next(r for r in rows if r["column"] == "name")
    assert name["top_value"] == "'=1+1"  # most frequent value is formula-like -> neutralised
    page = profile_html(env, dataset_name="<b>evil</b>", version_number=1)
    assert "<script" not in page and "&lt;b&gt;evil&lt;/b&gt;" in page
    rule = QualityRule.model_validate({"id": "r", "kind": "not_null", "columns": ["name"]})
    q = check_quality(
        pq,
        schema,
        QualityConfig(rules=[rule]),
        ctx,
        rejected_line_count=0,
        dataset_version_id=None,
        artifact_digest="x",
    )
    qrows = list(csv.DictReader(io.StringIO(quality_csv(q))))
    assert [r["rule_id"] for r in qrows] == ["import_type_conformance", "r"]
    assert qrows[1]["status"] == "passed"
