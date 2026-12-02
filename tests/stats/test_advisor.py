"""Deterministic advisor rules (docs/methods/advisor.md) and result exports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from axiom_engine.contracts.schema import LogicalType
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.advisor import AdvisorRequest, advise
from axiom_engine.stats.registry import get_method
from axiom_engine.stats.report import result_html, summary_csv, table_csv
from tests.stats.helpers import run, write_table

F, S, INT, D = LogicalType.FLOAT, LogicalType.STRING, LogicalType.INTEGER, LogicalType.DATE


@pytest.fixture
def data(tmp_path: Path) -> tuple[Path, Any]:
    import datetime as dt

    n = 24
    return write_table(
        tmp_path / "a.parquet",
        {
            "y": (F, [float(i % 7) + (i % 3) for i in range(n)]),
            "y2": (F, [float(i % 5) for i in range(n)]),
            "rating": (INT, [i % 5 + 1 for i in range(n)]),
            "g2": (S, ["a", "b"] * (n // 2)),
            "g3": (S, ["x", "y", "z"] * (n // 3)),
            "flag": (S, (["yes"] * 3 + ["no"] * 9) * 2),
            "day": (D, [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(n)]),
        },
    )


def rec(tmp_path: Path, data: tuple[Path, Any], **req: Any) -> Any:
    p, s = data
    return advise(p, s, AdvisorRequest(**req), ExecutionContext(tmp_path / "ctx"))


def test_two_groups_numeric_recommends_welch_first(tmp_path: Path, data: tuple[Path, Any]) -> None:
    out = rec(tmp_path, data, goal="compare_groups", outcome="y", group="g2")
    ids = [r.method_id for r in out.recommendations]
    assert ids == [
        "test.t_independent",
        "test.mann_whitney",
        "test.permutation",
        "test.bootstrap_ci",
    ]
    first = out.recommendations[0]
    assert (
        first.primary
        and first.config["equal_variances"] is False
        and first.config["groups"] == ["a", "b"]
    )
    assert out.facts["group_levels"] == 2 and out.facts["smallest_group_n"] == 12
    assert any("pre-tests" in n for n in out.notes)  # no normality-based selection


def test_many_groups_and_ordinal_outcomes(tmp_path: Path, data: tuple[Path, Any]) -> None:
    three = rec(tmp_path, data, goal="compare_groups", outcome="y", group="g3")
    assert [r.method_id for r in three.recommendations] == [
        "test.anova_oneway",
        "test.anova_oneway",
        "test.kruskal",
    ]
    assert three.recommendations[0].config["welch"] is True
    ordinal = rec(
        tmp_path, data, goal="compare_groups", outcome="rating", outcome_scale="ordinal", group="g2"
    )
    assert ordinal.recommendations[0].method_id == "test.mann_whitney"


def test_association_prefers_fisher_for_sparse_2x2(tmp_path: Path, data: tuple[Path, Any]) -> None:
    out = rec(tmp_path, data, goal="association", outcome="flag", group="g2")
    assert out.facts["table_shape"] == [2, 2]
    assert out.recommendations[0].method_id == "test.fisher_exact"  # expected counts 3 < 5
    dense = rec(tmp_path, data, goal="association", outcome="g3", group="g2")
    assert dense.recommendations[0].method_id == "test.chi_square"


def test_predict_binary_outcome_prefills_minority_event(
    tmp_path: Path, data: tuple[Path, Any]
) -> None:
    out = rec(tmp_path, data, goal="predict", outcome="flag", predictors=["y"])
    r = out.recommendations[0]
    assert r.method_id == "reg.logistic" and r.config["event"] == "yes"
    assert any("confirm" in c for c in r.caveats)
    lin = rec(tmp_path, data, goal="predict", outcome="y", predictors=["y2", "g3"])
    assert lin.recommendations[0].method_id == "reg.linear"


def test_every_recommendation_is_a_valid_configuration(
    tmp_path: Path, data: tuple[Path, Any]
) -> None:
    """Each prefilled config passes the method's own validation (it can run as shown)."""
    p, s = data
    requests = [
        {"goal": "describe", "outcome": "y"},
        {"goal": "describe", "outcome": "g3"},
        {"goal": "compare_groups", "outcome": "y", "group": "g2"},
        {"goal": "compare_groups", "outcome": "y", "group": "g3"},
        {"goal": "compare_paired", "outcome": "y", "second": "y2"},
        {"goal": "compare_to_value", "outcome": "y", "value": 3},
        {"goal": "relationship", "outcome": "y", "second": "y2"},
        {"goal": "predict", "outcome": "y", "predictors": ["y2"]},
        {"goal": "predict", "outcome": "flag", "predictors": ["y"]},
        {"goal": "association", "outcome": "flag", "group": "g2"},
        {"goal": "kpi_trend", "outcome": "y", "time_column": "day"},
        {"goal": "kpi_breakdown", "outcome": "y", "group": "g3"},
        {"goal": "anomalies", "time_column": "day"},
        {"goal": "missing_data", "outcome": "y", "group": "g2"},
        {"goal": "outliers", "outcome": "y"},
    ]
    for req in requests:
        out = advise(p, s, AdvisorRequest(**req), ExecutionContext(tmp_path / "ctx"))
        assert out.recommendations and out.recommendations[0].primary
        for r in out.recommendations:
            method = get_method(r.method_id)
            method.validate(s, method.parse(r.config))
            env = run(tmp_path, r.method_id, p, s, r.config)  # and actually runs
            assert env.method.id == r.method_id


def test_advisor_errors(tmp_path: Path, data: tuple[Path, Any]) -> None:
    for req, code in [
        ({"goal": "compare_groups", "outcome": "y"}, "advisor_missing_role"),
        ({"goal": "compare_groups", "outcome": "y", "group": "nope"}, "unknown_column"),
        ({"goal": "kpi_trend", "time_column": "g2"}, "invalid_variable"),
        ({"goal": "compare_to_value", "outcome": "y"}, "advisor_missing_role"),
    ]:
        with pytest.raises(EngineError) as exc:
            rec(tmp_path, data, **req)
        assert exc.value.code == code


def test_exports_are_derived_from_the_envelope(tmp_path: Path, data: tuple[Path, Any]) -> None:
    p, s = data
    env = run(
        tmp_path, "test.t_independent", p, s, {"outcome": {"column": "y"}, "group_column": "g2"}
    )
    csv_text = table_csv(env, "groups")
    assert csv_text.splitlines()[0] == "group,n,mean,sd,median,min,max"
    summary = summary_csv(env)
    assert "Welch's t" in summary and "Hedges' g" in summary
    html = result_html(env, title="<script>alert(1)</script>")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert env.inputs[0].artifact_digest in html and "Assumption checks" in html
    with pytest.raises(EngineError):
        table_csv(env, "nope")


def test_csv_export_neutralises_formulas(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "f.parquet", {"v": (S, ["=HYPERLINK(1)", "=HYPERLINK(1)", "ok"])})
    env = run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "v"}})
    assert "'=HYPERLINK(1)" in table_csv(env, "frequencies")
