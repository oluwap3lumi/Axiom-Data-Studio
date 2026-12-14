"""Qualitative analysis core (P5C): pure, storage-independent functions.

* Texts are immutable. Offsets are Unicode code-point indices into the exact stored text
  (Python ``str`` indexing); every evidence span carries a copy of its quote and the quote's
  sha256, and is re-checked against the stored text on creation and on export.
* Codebooks are hierarchical; each revision is a complete snapshot. Code ids are stable
  across revisions (rename/move keeps the id); retiring keeps the code in history.
* Machine suggestions are deterministic keyword rules (no model, no network), produced only
  when the caller opts in; they are ``suggested`` until a person approves them and are never
  counted as approved codes.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from axiom_engine.errors import EngineError
from axiom_engine.reporting.exports import safe_cell

MAX_TEXT_CHARS = 2_000_000
MAX_CODES = 500
MAX_DEPTH = 6


class Code(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12], pattern=r"^[0-9a-z]{6,32}$")
    name: str = Field(min_length=1, max_length=120)
    parent_id: str | None = None
    description: str = Field("", max_length=2000)
    keywords: list[str] = Field(
        default_factory=list, max_length=50, description="For optional keyword suggestions"
    )
    retired: bool = False


class CodebookSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    codes: list[Code] = Field(default_factory=list, max_length=MAX_CODES)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_text(text: str) -> None:
    if len(text) > MAX_TEXT_CHARS:
        raise EngineError(
            "document_too_large", f"Documents are limited to {MAX_TEXT_CHARS:,} characters."
        )
    if "\x00" in text:
        raise EngineError("invalid_text", "The text contains NUL characters.")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:  # e.g. a lone surrogate
        raise EngineError("invalid_text", "The text is not valid Unicode.") from exc


def validate_codebook(
    snapshot: CodebookSnapshot, previous: CodebookSnapshot | None = None
) -> list[str]:
    """Structural checks; returns change notes against the previous revision."""
    by_id = {c.id: c for c in snapshot.codes}
    if len(by_id) != len(snapshot.codes):
        raise EngineError("invalid_codebook", "Code ids must be unique.")
    for c in snapshot.codes:
        if c.parent_id is not None and c.parent_id not in by_id:
            raise EngineError("invalid_codebook", f"Code '{c.name}' has an unknown parent.")
        depth, cur, seen = 0, c, {c.id}
        while cur.parent_id is not None:
            cur = by_id[cur.parent_id]
            if cur.id in seen:
                raise EngineError("invalid_codebook", f"Code '{c.name}' is part of a parent cycle.")
            seen.add(cur.id)
            depth += 1
            if depth > MAX_DEPTH:
                raise EngineError(
                    "invalid_codebook", f"Codebook hierarchy deeper than {MAX_DEPTH} levels."
                )
    siblings: dict[tuple[str | None, str], int] = Counter(
        (c.parent_id, c.name.strip().casefold()) for c in snapshot.codes if not c.retired
    )
    dup = [name for (_, name), n in siblings.items() if n > 1]
    if dup:
        raise EngineError(
            "invalid_codebook", f"Active codes with the same name under one parent: {sorted(dup)}."
        )
    notes: list[str] = []
    if previous is not None:
        old = {c.id: c for c in previous.codes}
        missing = sorted(set(old) - set(by_id))
        if missing:
            raise EngineError(
                "invalid_codebook",
                "Codes cannot be deleted from a codebook (history and evidence refer to them); retire them instead.",
                {"missing": missing},
            )
        for cid, c in by_id.items():
            o = old.get(cid)
            if o is None:
                notes.append(f"added '{c.name}'")
                continue
            if o.name != c.name:
                notes.append(f"renamed '{o.name}' → '{c.name}'")
            if o.parent_id != c.parent_id:
                notes.append(f"moved '{c.name}'")
            if o.description != c.description:
                notes.append(f"redefined '{c.name}'")
            if o.retired != c.retired:
                notes.append(f"{'retired' if c.retired else 'reinstated'} '{c.name}'")
            if o.keywords != c.keywords:
                notes.append(f"keywords of '{c.name}' changed")
    return notes


def code_path(snapshot: CodebookSnapshot, code_id: str) -> str:
    by_id = {c.id: c for c in snapshot.codes}
    parts = []
    cur = by_id.get(code_id)
    while cur is not None:
        parts.append(cur.name)
        cur = by_id.get(cur.parent_id) if cur.parent_id else None
    return " / ".join(reversed(parts))


def check_span(text: str, start: int, end: int, quote: str | None = None) -> str:
    """Return the exact quote for [start, end) after validating offsets (and the quote)."""
    if not 0 <= start < end <= len(text):
        raise EngineError(
            "invalid_span", f"Span [{start}, {end}) is outside the document (length {len(text)})."
        )
    exact = text[start:end]
    if quote is not None and quote != exact:
        raise EngineError(
            "span_mismatch",
            "The selected text does not match the stored document at these offsets (offsets must be Unicode code points).",
        )
    return exact


# --- machine suggestions (opt-in, deterministic) ----------------------------------------
class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code_id: str
    start: int
    end: int
    quote: str
    rule: str


def suggest(text: str, snapshot: CodebookSnapshot, *, max_per_code: int = 50) -> list[Suggestion]:
    """Whole-word, case-insensitive keyword matches for active codes with keywords."""
    out: list[Suggestion] = []
    for c in snapshot.codes:
        if c.retired:
            continue
        hits = 0
        for raw in c.keywords:
            kw = raw.strip()
            if not kw:
                continue
            for m in re.finditer(rf"(?<!\w){re.escape(kw)}(?!\w)", text, flags=re.IGNORECASE):
                out.append(
                    Suggestion(
                        code_id=c.id,
                        start=m.start(),
                        end=m.end(),
                        quote=m.group(0),
                        rule=f"keyword '{kw}'",
                    )
                )
                hits += 1
                if hits >= max_per_code:
                    break
            if hits >= max_per_code:
                break
    return sorted(out, key=lambda s: (s.start, s.code_id))


# --- analysis ----------------------------------------------------------------------------
Unit = Literal["document", "overlap"]


def cooccurrence(
    annotations: Iterable[dict[str, Any]], code_ids: Sequence[str], unit: Unit = "document"
) -> list[list[int]]:
    """Symmetric matrix over approved annotations. ``document``: number of documents where both
    codes occur; ``overlap``: number of span pairs that overlap in the same document.
    Diagonal: documents containing the code (document) or spans of the code (overlap)."""
    idx = {c: i for i, c in enumerate(code_ids)}
    m = [[0] * len(code_ids) for _ in code_ids]
    by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in annotations:
        if a["code_id"] in idx:
            by_doc[a["document_id"]].append(a)
    for spans in by_doc.values():
        if unit == "document":
            present = sorted({idx[a["code_id"]] for a in spans})
            for i in present:
                for j in present:
                    m[i][j] += 1
        else:
            for a in spans:
                m[idx[a["code_id"]]][idx[a["code_id"]]] += 1
            for x in range(len(spans)):
                for y in range(x + 1, len(spans)):
                    a, b = spans[x], spans[y]
                    if (
                        a["code_id"] != b["code_id"]
                        and a["start"] < b["end"]
                        and b["start"] < a["end"]
                    ):
                        i, j = idx[a["code_id"]], idx[b["code_id"]]
                        m[i][j] += 1
                        m[j][i] += 1
    return m


def crosstab_by_attribute(
    annotations: Iterable[dict[str, Any]],
    documents: Sequence[dict[str, Any]],
    code_ids: Sequence[str],
    attribute: str,
) -> tuple[list[str], list[list[Any]]]:
    """Rows: codes; columns: attribute values; cells: number of documents (respondents) with
    the code, plus the column total of documents (denominator) and the share."""
    groups: dict[str, set[str]] = defaultdict(set)
    for d in documents:
        v = d.get("attributes", {}).get(attribute)
        groups["(missing)" if v is None or v == "" else str(v)].add(d["id"])
    levels = sorted(groups)
    with_code: dict[str, set[str]] = defaultdict(set)
    for a in annotations:
        with_code[a["code_id"]].add(a["document_id"])
    rows = []
    for c in code_ids:
        row: list[Any] = [c]
        for lv in levels:
            n = len(with_code[c] & groups[lv])
            row += [n, round(n / len(groups[lv]), 6) if groups[lv] else None]
        rows.append(row)
    rows.append(["(documents)", *[x for lv in levels for x in (len(groups[lv]), None)]])
    return levels, rows


# --- exports -----------------------------------------------------------------------------
def _csv(header: list[str], rows: Iterable[list[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for r in rows:
        w.writerow([safe_cell(v) for v in r])
    return buf.getvalue()


def codebook_csv(snapshot: CodebookSnapshot) -> str:
    return _csv(
        ["code_id", "path", "name", "parent_id", "description", "keywords", "retired"],
        (
            [
                c.id,
                code_path(snapshot, c.id),
                c.name,
                c.parent_id or "",
                c.description,
                "; ".join(c.keywords),
                c.retired,
            ]
            for c in snapshot.codes
        ),
    )


def annotations_csv(rows: Iterable[dict[str, Any]]) -> str:
    """Evidence references: document id/version/sha256, offsets, exact quote and its hash."""
    return _csv(
        [
            "annotation_id",
            "document_id",
            "document_external_id",
            "document_version",
            "document_sha256",
            "code_id",
            "code_path",
            "start",
            "end",
            "quote",
            "quote_sha256",
            "origin",
            "status",
            "codebook_revision",
            "memo",
        ],
        (
            [
                a["id"],
                a["document_id"],
                a.get("external_id") or "",
                a["document_version"],
                a["document_sha256"],
                a["code_id"],
                a["code_path"],
                a["start"],
                a["end"],
                a["quote"],
                a["quote_sha256"],
                a["origin"],
                a["status"],
                a["codebook_revision"],
                a.get("memo") or "",
            ]
            for a in rows
        ),
    )
