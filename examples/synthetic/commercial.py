"""Deterministic synthetic commercial data (SYNTHETIC — not real business data).

Usage::

    uv run python examples/synthetic/commercial.py --out examples/data --rows 100000 --seed 42

Generates ``orders_<rows>.csv`` with a documented data-generating process (see
``examples/synthetic/README.md``). Uses only the Python standard library so the output
depends only on the seed and the generator version.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import random
from pathlib import Path

GENERATOR_VERSION = 1
REGIONS = ("North", "South", "East", "West", "Central")
CHANNELS = ("store", "online", "partner")
HEADER = (
    "order_id",
    "customer_id",
    "region",
    "channel",
    "order_date",
    "quantity",
    "unit_price",
    "amount",
    "discount_rate",
    "is_returned",
)


def generate_orders(path: Path, rows: int, seed: int = 42) -> Path:
    """Write ``rows`` synthetic orders. amount = quantity * unit_price * (1 - discount)."""
    rng = random.Random(seed)
    start = dt.date(2024, 1, 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        for i in range(rows):
            qty = rng.randint(1, 12)
            price = round(rng.uniform(2.0, 250.0), 2)
            discount = rng.choice((0.0, 0.0, 0.0, 0.05, 0.10, 0.15))
            amount = round(qty * price * (1 - discount), 2)
            w.writerow(
                (
                    100000 + i,
                    f"C{rng.randint(1, max(1, rows // 8)):06d}",
                    rng.choice(REGIONS),
                    rng.choice(CHANNELS),
                    (start + dt.timedelta(days=rng.randint(0, 364))).isoformat(),
                    qty,
                    f"{price:.2f}",
                    f"{amount:.2f}",
                    f"{discount:.2f}",
                    "true" if rng.random() < 0.04 else "false",
                )
            )
    return path


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, default=Path("examples/data"))
    p.add_argument("--rows", type=int, default=10_000)
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()
    out = generate_orders(args.out / f"orders_{args.rows}.csv", args.rows, args.seed)
    print(f"wrote {out} (rows={args.rows}, seed={args.seed}, generator v{GENERATOR_VERSION})")


if __name__ == "__main__":
    main()
