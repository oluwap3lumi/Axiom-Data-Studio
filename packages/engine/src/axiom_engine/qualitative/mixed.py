"""Mixed methods (P5C): link coded qualitative summaries to structured data on an explicit key.

Per document key (the respondent/source id), approved annotations become counts per code.
They are joined to a dataset version on a user-chosen key column. Keys are compared as text
(``CAST(... AS VARCHAR)``, exact, case-sensitive; stated in the result). The join is a LEFT
JOIN from the dataset, so every structured row is kept (with NULL counts when no document
matches) and unmatched keys on both sides are reported, never silently dropped. Duplicate
keys in the dataset are refused (they would multiply qualitative evidence).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from axiom_engine.contracts.schema import quote_ident, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext

MAX_REPORTED = 50


class JoinReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key_column: str
    key_comparison: str
    dataset_rows: int
    documents: int
    matched_documents: int
    unmatched_documents: list[str]
    unmatched_documents_total: int
    dataset_rows_without_documents: int
    code_columns: dict[str, str]
    output_rows: int


def _column_name(path: str, taken: set[str]) -> str:
    base = "code_" + re.sub(r"[^0-9A-Za-z]+", "_", path).strip("_").lower()[:60]
    name, i = base, 2
    while name in taken:
        name, i = f"{base}_{i}", i + 1
    taken.add(name)
    return name


def mixed_join(
    dataset: Path,
    key_column: str,
    counts: dict[str, dict[str, int]],
    code_paths: dict[str, str],
    *,
    out: Path,
    ctx: ExecutionContext,
    existing_columns: list[str],
) -> JoinReport:
    """``counts``: document key → code id → approved annotation count."""
    import pandas as pd  # noqa: PLC0415

    taken = set(existing_columns)
    cols = {cid: _column_name(code_paths[cid], taken) for cid in code_paths}
    flag = "has_document"
    while flag in taken:
        flag += "_"
    rows = [{"__key": k, **{cols[c]: int(v.get(c, 0)) for c in cols}} for k, v in counts.items()]
    frame = pd.DataFrame(rows, columns=["__key", *cols.values()]).astype(
        {c: "int64" for c in cols.values()}
    )
    src = quote_literal(str(dataset))
    key = quote_ident(key_column)
    with ctx.connect() as con:
        con.register("q", frame)
        n_rows = int(con.execute(f"SELECT count(*) FROM read_parquet({src})").fetchall()[0][0])
        dup = con.execute(
            f"SELECT CAST({key} AS VARCHAR) AS k, count(*) FROM read_parquet({src}) WHERE {key} IS NOT NULL GROUP BY 1 HAVING count(*) > 1 LIMIT 5"
        ).fetchall()
        if dup:
            raise EngineError(
                "duplicate_join_keys",
                f"The key column '{key_column}' has duplicate values (e.g. {[d[0] for d in dup]}); one row per respondent is required.",
                {"examples": [d[0] for d in dup]},
            )
        unmatched = [
            r[0]
            for r in con.execute(
                f"SELECT q.__key FROM q LEFT JOIN (SELECT CAST({key} AS VARCHAR) AS k FROM read_parquet({src})) s ON s.k = q.__key WHERE s.k IS NULL ORDER BY 1"
            ).fetchall()
        ]
        no_doc = int(
            con.execute(
                f"SELECT count(*) FROM read_parquet({src}) s LEFT JOIN q ON q.__key = CAST(s.{key} AS VARCHAR) WHERE q.__key IS NULL"
            ).fetchall()[0][0]
        )
        select = ", ".join(f"q.{quote_ident(c)}" for c in cols.values())
        sql = (
            f"SELECT s.* EXCLUDE (__rn, file_row_number){', ' + select if select else ''}, q.__key IS NOT NULL AS {quote_ident(flag)} "
            f"FROM (SELECT *, file_row_number AS __rn FROM read_parquet({src}, file_row_number=true)) s "
            f"LEFT JOIN q ON q.__key = CAST(s.{key} AS VARCHAR) ORDER BY s.__rn"
        )
        con.execute(f"COPY ({sql}) TO {quote_literal(str(out))} (FORMAT parquet)").fetchall()
        n_out = int(
            con.execute(f"SELECT count(*) FROM read_parquet({quote_literal(str(out))})").fetchall()[
                0
            ][0]
        )
    return JoinReport(
        key_column=key_column,
        key_comparison="exact text match: CAST(key AS VARCHAR) = document key",
        dataset_rows=n_rows,
        documents=len(counts),
        matched_documents=len(counts) - len(unmatched),
        unmatched_documents=unmatched[:MAX_REPORTED],
        unmatched_documents_total=len(unmatched),
        dataset_rows_without_documents=no_doc,
        code_columns={cols[c]: code_paths[c] for c in cols},
        output_rows=n_out,
    )


def counts_by_key(
    annotations: list[dict[str, Any]], key_of: dict[str, str]
) -> dict[str, dict[str, int]]:
    """Approved annotation counts per document key and code (documents without approved codes
    still appear with zero counts so that they are matched/unmatched explicitly)."""
    out: dict[str, dict[str, int]] = {k: {} for k in key_of.values()}
    for a in annotations:
        k = key_of.get(a["document_id"])
        if k is None:
            continue
        out[k][a["code_id"]] = out[k].get(a["code_id"], 0) + 1
    return out
