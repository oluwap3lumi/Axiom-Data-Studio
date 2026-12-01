"""Deterministic builders for binary fixtures (XLSX, Parquet) from the golden orders.

Binary fixtures are generated at test time from these literal rows instead of being
committed, so their content is reviewable as code. The rows equal tests/fixtures/orders_golden.csv.
"""

from __future__ import annotations

import datetime as dt
import zipfile
from pathlib import Path
from typing import Any

import duckdb
from openpyxl import Workbook

HEADER = ["order_id", "customer_id", "region", "order_date", "amount", "quantity", "is_returned"]
D = dt.date
GOLDEN_ROWS: list[list[Any]] = [
    [1001, "C01", "North", D(2024, 1, 5), 120.50, 2, False],
    [1002, "C02", "South", D(2024, 1, 6), 80.00, 1, False],
    [1003, "C01", "North", D(2024, 1, 6), None, 3, True],
    [1004, "C03", "East", D(2024, 1, 7), 200.25, 4, False],
    [1005, "C02", "South, Coastal", D(2024, 1, 8), 80.00, 1, False],
    [1006, "C04", None, D(2024, 1, 9), 15.75, 1, True],
    [1004, "C03", "East", D(2024, 1, 7), 200.25, 4, False],
    [1008, "C05", "Nörd", D(2024, 1, 10), 95.00, None, False],
]


def write_golden_xlsx(path: Path, *, header_row: int = 1, sheet: str = "Orders") -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet
    for _ in range(header_row - 1):
        ws.append(["Synthetic export — title row"])
    ws.append(HEADER)
    for row in GOLDEN_ROWS:
        ws.append(row)
    other = wb.create_sheet("Notes")
    other.append(["This sheet is not imported"])
    wb.save(path)
    return path


def write_golden_parquet(path: Path) -> Path:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (order_id BIGINT, customer_id VARCHAR, region VARCHAR, order_date DATE, "
        "amount DOUBLE, quantity BIGINT, is_returned BOOLEAN)"
    )
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)", GOLDEN_ROWS)
    con.execute(f"COPY (SELECT * FROM t) TO '{path.as_posix()}' (FORMAT parquet)")
    con.close()
    return path


def write_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path
