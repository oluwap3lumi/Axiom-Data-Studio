"""P5C mixed-methods join: explicit key, LEFT JOIN keeps every structured row with native
types, unmatched keys on both sides reported, duplicate keys refused."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.qualitative.mixed import counts_by_key, mixed_join
from tests.ml.helpers import F, I, S
from tests.stats.helpers import write_table


def test_join_counts_matches_and_misses(tmp_path: Path) -> None:
    path, _ = write_table(
        tmp_path / "survey.parquet",
        {
            "rid": (I, [1, 2, 3, 4]),
            "age": (F, [31.0, 45.0, None, 52.0]),
            "region": (S, ["n", "s", "n", "s"]),
        },
    )
    ann = [
        {"document_id": "d1", "code_id": "wait"},
        {"document_id": "d1", "code_id": "wait"},
        {"document_id": "d1", "code_id": "price"},
        {"document_id": "d2", "code_id": "price"},
        {"document_id": "d9", "code_id": "wait"},
    ]
    key_of = {"d1": "1", "d2": "2", "d5": "5", "d9": "9"}  # d5: a document without codes
    counts = counts_by_key(ann, key_of)
    assert counts == {"1": {"wait": 2, "price": 1}, "2": {"price": 1}, "5": {}, "9": {"wait": 1}}
    out = tmp_path / "joined.parquet"
    rep = mixed_join(
        path,
        "rid",
        counts,
        {"wait": "Service / Wait", "price": "Price"},
        out=out,
        ctx=ExecutionContext(tmp_path / "c"),
        existing_columns=["rid", "age", "region"],
    )
    assert (rep.dataset_rows, rep.output_rows, rep.documents, rep.matched_documents) == (4, 4, 4, 2)
    assert rep.unmatched_documents == ["5", "9"] and rep.dataset_rows_without_documents == 2
    assert rep.code_columns == {"code_service_wait": "Service / Wait", "code_price": "Price"}
    rows = duckdb.sql(
        "SELECT rid, typeof(rid), age, code_service_wait, code_price, has_document "
        f"FROM read_parquet('{out.as_posix()}')"
    ).fetchall()
    cols = [d[0] for d in duckdb.sql(f"SELECT * FROM read_parquet('{out.as_posix()}')").description]
    assert cols == ["rid", "age", "region", "code_service_wait", "code_price", "has_document"]
    assert rows == [
        (1, "BIGINT", 31.0, 2, 1, True),
        (2, "BIGINT", 45.0, 0, 1, True),
        (3, "BIGINT", None, None, None, False),
        (4, "BIGINT", 52.0, None, None, False),
    ]


def test_duplicate_keys_are_refused(tmp_path: Path) -> None:
    path, _ = write_table(tmp_path / "dup.parquet", {"rid": (S, ["a", "a", "b"])})
    with pytest.raises(EngineError) as exc:
        mixed_join(
            path,
            "rid",
            {"a": {}},
            {},
            out=tmp_path / "o.parquet",
            ctx=ExecutionContext(tmp_path / "c"),
            existing_columns=["rid"],
        )
    assert exc.value.code == "duplicate_join_keys"
