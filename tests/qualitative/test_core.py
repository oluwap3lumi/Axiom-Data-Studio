"""P5C core: exact spans (incl. non-BMP text), codebook revision rules, deterministic opt-in
suggestions, co-occurrence and cross-tab counts against hand-computed values, exports."""

from __future__ import annotations

import csv
import io

import pytest

from axiom_engine.errors import EngineError
from axiom_engine.qualitative.core import (
    Code,
    CodebookSnapshot,
    annotations_csv,
    check_span,
    codebook_csv,
    cooccurrence,
    crosstab_by_attribute,
    sha256_text,
    suggest,
    validate_codebook,
)

TEXT = "Café staff were kind 😀 but the wait was long. Price felt fair; the wait, again, too long."


def test_spans_use_code_points_and_must_match_exactly() -> None:
    start = TEXT.index("but")  # after an emoji: UTF-16 offsets would differ by 1
    quote = check_span(TEXT, start, start + 3, "but")
    assert quote == "but"
    with pytest.raises(EngineError) as exc:
        check_span(TEXT, start + 1, start + 4, "but")  # a UTF-16 offset would land here
    assert exc.value.code == "span_mismatch"
    for bad in ((-1, 3), (5, 5), (0, len(TEXT) + 1)):
        with pytest.raises(EngineError):
            check_span(TEXT, *bad)


def book(*codes: Code) -> CodebookSnapshot:
    return CodebookSnapshot(codes=list(codes))


def test_codebook_revisions_keep_ids_and_forbid_deletion() -> None:
    service = Code(id="svc000", name="Service")
    wait = Code(id="wait00", name="Waiting time", parent_id="svc000", keywords=["wait"])
    v1 = book(service, wait)
    assert validate_codebook(v1) == []
    v2 = book(service, wait.model_copy(update={"name": "Wait"}), Code(id="price0", name="Price"))
    assert validate_codebook(v2, v1) == ["renamed 'Waiting time' → 'Wait'", "added 'Price'"]
    with pytest.raises(EngineError) as exc:
        validate_codebook(book(service), v1)
    assert exc.value.code == "invalid_codebook" and "retire" in exc.value.message
    v3 = book(service, wait.model_copy(update={"retired": True}))
    assert validate_codebook(v3, v1) == ["retired 'Waiting time'"]
    for bad in (
        book(Code(id="a00000", name="A", parent_id="zzzzzz")),
        book(
            Code(id="a00000", name="A", parent_id="b00000"),
            Code(id="b00000", name="B", parent_id="a00000"),
        ),
        book(Code(id="a00000", name="Dup"), Code(id="b00000", name="dup")),
    ):
        with pytest.raises(EngineError):
            validate_codebook(bad)


def test_suggestions_are_deterministic_whole_word_matches() -> None:
    b = book(
        Code(id="wait00", name="Wait", keywords=["wait"]),
        Code(id="price0", name="Price", keywords=["price", "fair"]),
        Code(id="old000", name="Old", keywords=["kind"], retired=True),
    )
    s = suggest(TEXT, b)
    assert [(x.code_id, x.quote) for x in s] == [
        ("wait00", "wait"),
        ("price0", "Price"),
        ("price0", "fair"),
        ("wait00", "wait"),
    ]
    assert all(TEXT[x.start : x.end] == x.quote for x in s)
    assert suggest(TEXT, b) == s  # deterministic
    assert not suggest("awaiting", b)  # whole words only


def test_cooccurrence_and_crosstab_hand_counts() -> None:
    ann = [
        {"document_id": "d1", "code_id": "A", "start": 0, "end": 10},
        {"document_id": "d1", "code_id": "B", "start": 5, "end": 15},  # overlaps A
        {"document_id": "d1", "code_id": "B", "start": 20, "end": 25},
        {"document_id": "d2", "code_id": "A", "start": 0, "end": 4},
        {"document_id": "d2", "code_id": "B", "start": 10, "end": 12},  # same doc, no overlap
        {"document_id": "d3", "code_id": "A", "start": 0, "end": 4},
    ]
    assert cooccurrence(ann, ["A", "B"], "document") == [[3, 2], [2, 2]]
    assert cooccurrence(ann, ["A", "B"], "overlap") == [[3, 1], [1, 3]]
    docs = [
        {"id": "d1", "attributes": {"region": "north"}},
        {"id": "d2", "attributes": {"region": "south"}},
        {"id": "d3", "attributes": {"region": "north"}},
        {"id": "d4", "attributes": {}},
    ]
    levels, rows = crosstab_by_attribute(ann, docs, ["A", "B"], "region")
    assert levels == ["(missing)", "north", "south"]
    assert rows[0] == ["A", 0, 0.0, 2, 1.0, 1, 1.0]
    assert rows[1] == ["B", 0, 0.0, 1, 0.5, 1, 1.0]
    assert rows[2] == ["(documents)", 1, None, 2, None, 1, None]


def test_exports_are_formula_safe_and_carry_evidence() -> None:
    b = book(Code(id="svc000", name="=Service"), Code(id="wait00", name="Wait", parent_id="svc000"))
    rows = list(csv.reader(io.StringIO(codebook_csv(b))))
    assert rows[1][2].startswith("'=") and rows[2][1] == "'=Service / Wait"
    quote = TEXT[0:4]
    ann = [
        {
            "id": "a1",
            "document_id": "d1",
            "external_id": "R-01",
            "document_version": 1,
            "document_sha256": sha256_text(TEXT),
            "code_id": "wait00",
            "code_path": "=Service / Wait",
            "start": 0,
            "end": 4,
            "quote": quote,
            "quote_sha256": sha256_text(quote),
            "origin": "human",
            "status": "approved",
            "codebook_revision": 2,
        }
    ]
    out = list(csv.DictReader(io.StringIO(annotations_csv(ann))))
    assert out[0]["quote"] == "Café" and out[0]["quote_sha256"] == sha256_text("Café")
    assert out[0]["code_path"].startswith("'=")
