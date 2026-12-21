"""Which numbers assistant text may show."""

from __future__ import annotations

import pytest

from axiom_api.copilot.ledger import Ledger, segments


def _ledger() -> Ledger:
    led = Ledger()
    led.add_payload(
        {
            "rows": 1250,
            "columns": [{"name": "q3_sales"}, {"name": "0.73"}],
            "claims": [
                {
                    "ref": "C1",
                    "label": "mean: 95% CI lower",
                    "value": 0.03217,
                    "unit": None,
                    "evidence": {},
                },
                {"ref": "C2", "label": "gap", "value": -12.5, "unit": "k$", "evidence": {}},
                {"ref": "C3", "label": "p", "value": None, "unit": None, "evidence": {}},
            ],
        }
    )
    led.add_user_text("my budget is 40")
    return led


def _withheld(text: str) -> list[str]:
    return [s["text"] for s in segments(text, _ledger()) if s["type"] == "withheld"]


@pytest.mark.parametrize(
    "text",
    [
        "1,250 rows",
        "about 0.032",
        "3.2% of rows",
        "-12.5 lower",
        "a 95% interval",
        "column q3_sales",
        "1. First step\n2. Second step",
        "budget 40",
        "no numbers",
    ],
)
def test_supplied_numbers_are_shown(text: str) -> None:
    assert _withheld(text) == []


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        ("p = 0.004", ["0.004"]),
        ("p<.001", [".001"]),
        ("0.0 effect", ["0.0"]),  # over-rounding a nonzero value is not a match
        ("12.5 higher", ["12.5"]),  # the sign matters
        ("from 0.032-0.73", ["-0.73"]),
        ("r0.73", ["0.73"]),
        ("1.2e-5", ["1.2e-5"]),
        ("73%", ["73%"]),
        ("a value of 0.73", ["0.73"]),  # a column named "0.73" does not make 0.73 a result
        ("[[C9]]", ["[[C9]]"]),
        ("٤٢ rows", ["٤٢"]),  # Arabic-Indic digits
    ],
)
def test_other_numbers_are_withheld(text: str, bad: list[str]) -> None:
    assert _withheld(text) == bad


def test_claims_are_substituted_and_text_is_preserved() -> None:
    segs = segments("Gap [[C2]], p [[C3]], budget 40, guess 7.", _ledger())
    assert [(s["type"], s["text"]) for s in segs] == [
        ("text", "Gap "),
        ("claim", "-12.5 k$"),
        ("text", ", p "),
        ("claim", "not available"),
        ("text", ", budget "),
        ("user_number", "40"),
        ("text", ", guess "),
        ("withheld", "7"),
        ("text", "."),
    ]
