"""Number provenance for assistant text.

The model is asked to cite stored values as ``[[C3]]``; Axiom substitutes the stored value.
Any number the model types itself must match something it was actually given: a shared claim,
a number in an Axiom tool result, or a number the user typed (marked as the user's). Anything
else is withheld. The check is lexical: it proves a number was supplied by Axiom, not that the
sentence around it is right.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

_REF = re.compile(r"\[\[\s*(C\d+)\s*\]\]")
_NUM = re.compile(r"[-−+]?(?:\d+(?:,\d{3})+(?:\.\d+)?|\d*\.\d+|\d+)(?:[eE][-+]?\d+)?(?:\s?%)?")
_LIST_MARK = re.compile(r"(?m)^\s*\d{1,2}[.)](?=\s)")
# Names such as "q3_sales" may be repeated verbatim; strings that start with a digit may not.
_NAME = re.compile(r"[^\W\d_].*\d", re.S)
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


@dataclass
class Ledger:
    claims: dict[str, dict[str, Any]] = field(default_factory=dict)
    numbers: set[float] = field(default_factory=set)
    user_numbers: set[float] = field(default_factory=set)
    names: set[str] = field(default_factory=set)

    def add_payload(self, payload: Any) -> None:
        """Record what Axiom gave the model (tool result or approved share)."""
        if isinstance(payload, dict):
            if "ref" in payload and "value" in payload and "evidence" in payload:
                self.claims[payload["ref"]] = payload
                self.numbers |= {n for n, _, _ in numbers_in(str(payload.get("label", "")))}
            for v in payload.values():
                self.add_payload(v)
        elif isinstance(payload, list | tuple):
            for v in payload:
                self.add_payload(v)
        elif isinstance(payload, int | float) and not isinstance(payload, bool):
            if math.isfinite(payload):
                self.numbers.add(float(payload))
        elif isinstance(payload, str) and len(payload) <= 200 and _NAME.match(payload):
            self.names.add(payload)

    def add_user_text(self, text: str) -> None:
        self.user_numbers |= {n for n, _, _ in numbers_in(text)}


def numbers_in(text: str) -> list[tuple[float, int, bool]]:
    """(value, decimals, is_percent) for every number in ``text``."""
    return [_parse(m.group()) for m in _NUM.finditer(text)]


def _parse(token: str) -> tuple[float, int, bool]:
    pct = token.endswith("%")
    core = token.rstrip("%").strip().replace(",", "").replace("−", "-")
    mantissa = re.split(r"[eE]", core)[0]
    decimals = len(mantissa.split(".")[1]) if "." in mantissa else 0
    return float(core), decimals, pct


def _matches(written: float, decimals: int, known: float) -> bool:
    if written == known:
        return True
    # A rounded value is accepted only if rounding changed it by at most 5 %.
    return (
        known != 0
        and round(known, decimals) == written
        and abs(written - known) <= 0.05 * abs(known)
    )


def _known(token: str, joined: bool, pool: set[float]) -> bool:
    value, decimals, pct = _parse(token)
    options = [value, abs(value)] if joined else [value]  # "0.1-0.7" is a range, not a minus
    for v in options:
        for k in pool:
            if _matches(v, decimals, k) or (pct and _matches(v, decimals, k * 100)):
                return True
    return False


def segments(text: str, ledger: Ledger) -> list[dict[str, Any]]:
    """Split assistant text into text, claim, user_number and withheld segments."""
    out: list[dict[str, Any]] = []

    def push(kind: str, value: str) -> None:
        if not value:
            return
        if kind == "text" and out and out[-1]["type"] == "text":
            out[-1]["text"] += value
        else:
            out.append({"type": kind, "text": value})

    pos = 0
    for ref in _REF.finditer(text):
        _scan(text[pos : ref.start()], ledger, push)
        claim = ledger.claims.get(ref.group(1))
        if claim is None:
            push("withheld", ref.group())
        else:
            value = claim["value"]
            shown = "not available" if value is None else str(value)
            unit = f" {claim['unit']}" if claim.get("unit") else ""
            out.append({"type": "claim", "text": f"{shown}{unit}", "claim": claim})
        pos = ref.end()
    _scan(text[pos:], ledger, push)
    return out


def _scan(text: str, ledger: Ledger, push: Any) -> None:
    exempt = [m.span() for m in _LIST_MARK.finditer(text)]
    exempt += [m.span() for m in _UUID.finditer(text)]
    for name in ledger.names:
        exempt += [m.span() for m in re.finditer(rf"(?<!\w){re.escape(name)}(?!\w)", text)]
    pos = 0
    for m in _NUM.finditer(text):
        if any(a <= m.start() and m.end() <= b for a, b in exempt):
            continue
        joined = m.start() > 0 and text[m.start() - 1].isalnum()
        if _known(m.group(), joined, ledger.numbers):
            continue
        kind = "user_number" if _known(m.group(), joined, ledger.user_numbers) else "withheld"
        push("text", text[pos : m.start()])
        push(kind, m.group())
        pos = m.end()
    push("text", text[pos:])
