"""Verify an exported Axiom audit archive without Axiom (ADR-029).

    python audit_verify_standalone.py ARCHIVE_DIR --public-key <base64 Ed25519 key> [...]

Needs Python 3.10+ and the ``cryptography`` package, nothing from Axiom. This is a second,
independent implementation of the published formats, so an auditor can check the evidence
without trusting Axiom's own code. It checks that:

- every ``checkpoints/NNNNNNNNNN.json`` is an ``axiom-signature/1`` envelope whose Ed25519
  signature is valid, by one of the given public keys, and whose ``previous`` names the
  sha256 of the checkpoint before;
- every checkpoint's segment (``segments/FIRST-LAST.jsonl``) has the signed sha256;
- the events in the segments run 1, 2, 3, ... with no gap, each ``hash`` equals
  ``sha256(prev_hash + "\\n" + canonical(fields))`` and each ``prev_hash`` equals the hash
  of the event before (the first: 64 zeros);
- each checkpoint's ``event_seq`` and ``event_hash`` are the last event of its segment.

Prints a JSON report. Exit 0 if everything holds, 1 otherwise, 2 for usage errors.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

FORMAT = "axiom-signature/1"
GENESIS = "0" * 64
FIELDS = (
    "seq",
    "at",
    "user_id",
    "action",
    "outcome",
    "status",
    "project_id",
    "target",
    "request_id",
)
CHECKPOINT = re.compile(r"^(\d{10})\.json$")


def signed_bytes(statement: dict[str, Any]) -> bytes:
    body = json.dumps(statement, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return FORMAT.encode() + b"\n" + body.encode()


def envelope_sha256(envelope: dict[str, Any]) -> str:
    body = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


def event_hash(record: dict[str, Any]) -> str:
    fields = {k: record.get(k) for k in FIELDS}
    body = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{record.get('prev_hash')}\n{body}".encode()).hexdigest()


def check_signature(envelope: Any, trusted: dict[str, bytes]) -> str | None:
    """None if valid and trusted, else the reason."""
    if not isinstance(envelope, dict) or envelope.get("format") != FORMAT:
        return "not an Axiom signature"
    statement = envelope.get("statement")
    if not isinstance(statement, dict):
        return "no statement"
    try:
        public = base64.b64decode(str(envelope.get("public_key")), validate=True)
        signature = base64.b64decode(str(envelope.get("signature")), validate=True)
        Ed25519PublicKey.from_public_bytes(public).verify(signature, signed_bytes(statement))
    except (ValueError, InvalidSignature):
        return "signature does not match"
    kid = hashlib.sha256(public).hexdigest()[:16]
    if statement.get("key_id") != kid:
        return "key id does not match the key"
    if trusted.get(kid) != public:
        return "key not trusted"
    return None


def verify(directory: Path, keys: list[str]) -> dict[str, Any]:
    trusted = {}
    for text in keys:
        raw = base64.b64decode(text, validate=True)
        trusted[hashlib.sha256(raw).hexdigest()[:16]] = raw
    problems: list[str] = []
    paths = sorted(
        p for p in (directory / "checkpoints").glob("*.json") if CHECKPOINT.match(p.name)
    )
    prev_env, prev_event, expected, events = None, GENESIS, 1, 0
    for n, path in enumerate(paths, 1):
        if int(CHECKPOINT.match(path.name).group(1)) != n:  # type: ignore[union-attr]
            problems.append(f"checkpoint {n} is missing")
            break
        envelope = json.loads(path.read_text(encoding="utf-8"))
        reason = check_signature(envelope, trusted)
        if reason:
            problems.append(f"checkpoint {n}: {reason}")
            break
        st = envelope["statement"]
        if st.get("subject") != "audit-checkpoint" or st.get("checkpoint") != n:
            problems.append(f"checkpoint {n} describes something else")
            break
        previous = st.get("previous")
        want_previous = None if prev_env is None else envelope_sha256(prev_env)
        if (previous or {}).get("sha256") != want_previous:
            problems.append(f"checkpoint {n} does not follow checkpoint {n - 1}")
        segment = st.get("segment") or {}
        seg_path = directory / str(segment.get("name", ""))
        if (
            not re.fullmatch(r"segments/\d{12}-\d{12}\.jsonl", str(segment.get("name", "")))
            or not seg_path.is_file()
        ):
            problems.append(f"segment of checkpoint {n} is missing")
            break
        data = seg_path.read_bytes()
        if hashlib.sha256(data).hexdigest() != segment.get("sha256"):
            problems.append(f"segment of checkpoint {n} does not match its signature")
            break
        for line in data.splitlines():
            record = json.loads(line)
            seq = record.get("seq")
            if seq != expected:
                problems.append(f"event {expected} is missing")
            elif record.get("prev_hash") != prev_event:
                problems.append(f"event {seq} does not follow event {expected - 1}")
            if record.get("hash") != event_hash(record):
                problems.append(f"event {seq} was modified")
            prev_event, expected, events = str(record.get("hash")), int(seq) + 1, events + 1
        if prev_event != st.get("event_hash") or expected != int(st.get("event_seq", -1)) + 1:
            problems.append(f"the events do not end at checkpoint {n}")
        prev_env = envelope
    if not paths:
        problems.append("no checkpoints in the archive")
    return {
        "ok": not problems,
        "checkpoints": len(paths),
        "events": events,
        "last_seq": expected - 1,
        "last_hash": prev_event,
        "problems": problems[:100],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("archive")
    parser.add_argument("--public-key", action="append", required=True)
    args = parser.parse_args(argv)
    directory = Path(args.archive)
    if not (directory / "checkpoints").is_dir():
        print("error: not an audit archive (no checkpoints/ directory)", file=sys.stderr)
        return 2
    report = verify(directory, args.public_key)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
