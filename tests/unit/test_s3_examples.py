"""ADR-024: the example bucket and IAM policies in deploy/s3/ parse and stay placeholders."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "deploy" / "s3"
FILES = sorted(EXAMPLES.rglob("*.json"))


def test_examples_exist() -> None:
    names = {p.relative_to(EXAMPLES).as_posix() for p in FILES}
    assert {"aws/bucket-policy.json", "aws/iam-app.json", "aws/iam-maintenance.json"} <= names
    assert {"aws/lifecycle.json", "minio/policy-app.json"} <= names


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_example_parses_and_uses_placeholders_only(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    json.loads(text)
    accounts = set(re.findall(r"\b\d{12}\b", text))
    assert accounts <= {"111122223333"}  # AWS's documentation account number
    assert "AKIA" not in text and "secret" not in text.lower()


def _statements(name: str) -> list[dict[str, object]]:
    doc = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
    return list(doc["Statement"])


def test_bucket_policy_denies_plain_http_unencrypted_uploads_and_acls() -> None:
    sids = {s["Sid"] for s in _statements("aws/bucket-policy.json")}
    assert {"DenyPlainHttp", "DenyUploadsWithoutKms", "DenyAclChanges"} <= sids
    assert all(s["Effect"] == "Deny" for s in _statements("aws/bucket-policy.json"))


def _actions(name: str) -> set[str]:
    out: set[str] = set()
    for s in _statements(name):
        acts = s["Action"]
        out |= {acts} if isinstance(acts, str) else set(acts)  # type: ignore[arg-type]
        assert "*" not in str(s["Action"])
    return out


@pytest.mark.parametrize("name", ["aws/iam-app.json", "minio/policy-app.json"])
def test_the_app_cannot_delete_or_change_acls(name: str) -> None:
    actions = _actions(name)
    assert not {a for a in actions if "Delete" in a or ("Acl" in a and a.startswith("s3:Put"))}
    assert {"s3:GetObject", "s3:PutObject", "s3:ListBucket"} <= actions


def test_only_maintenance_may_delete() -> None:
    assert "s3:DeleteObject" in _actions("aws/iam-maintenance.json")
    assert "s3:DeleteObject" in _actions("minio/policy-maintenance.json")
