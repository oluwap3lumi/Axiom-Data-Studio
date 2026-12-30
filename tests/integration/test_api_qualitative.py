"""P5C gate through the API: spans resolve to the exact immutable text, codebook revisions
preserve history, exports match annotations, suggestions never count as approved codes, and
the mixed-methods join reports matches and misses."""

from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api.persistence.models import Artifact, QualAnnotation, QualDocument
from axiom_api.state import AppState
from axiom_engine.qualitative.core import sha256_text
from axiom_runner.worker import Runner
from tests.integration.test_api_workflows import _import, _project

V1 = "/api/v1"
# CRLF, an emoji (one code point, two UTF-16 units) and a combining accent.
TEXT = "Q: How was it?\r\nA: Kind staff 😀 but the wait was long. Café price felt fair."
CODES: list[dict[str, Any]] = [
    {"id": "svc000", "name": "Service"},
    {"id": "wait00", "name": "Waiting", "parent_id": "svc000", "keywords": ["wait"]},
    {"id": "price0", "name": "Price", "keywords": ["price"]},
]


def _ok(response: Any, status: int = 201) -> Any:
    assert response.status_code == status, response.text
    return response.json()


def _doc(client: TestClient, pid: str, text: str = TEXT, key: str = "R1", **attrs: Any) -> Any:
    body = {"name": f"Interview {key}", "text": text, "external_id": key, "attributes": attrs}
    return _ok(client.post(f"{V1}/projects/{pid}/documents", json=body))


def _book(client: TestClient, pid: str) -> Any:
    body = {"name": "Themes", "snapshot": {"codes": CODES}}
    return _ok(client.post(f"{V1}/projects/{pid}/codebooks", json=body))


def _annotate(
    client: TestClient, doc: Any, book: Any, code: str, quote: str, *, text: str = TEXT
) -> Any:
    start = text.index(quote)
    body = {
        "codebook_id": book["id"],
        "code_id": code,
        "start": start,
        "end": start + len(quote),
        "quote": quote,
    }
    return client.post(f"{V1}/documents/{doc['id']}/annotations", json=body)


def test_spans_resolve_to_exact_immutable_text(client: TestClient, state: AppState) -> None:
    pid = _project(client, "Spans")
    doc, book = _doc(client, pid), _book(client, pid)
    read = _ok(client.get(f"{V1}/documents/{doc['id']}"), 200)
    assert read["text"] == TEXT  # \r\n, emoji and combining accent survive storage
    assert read["sha256"] == sha256_text(TEXT) and read["char_length"] == len(TEXT)

    a = _ok(_annotate(client, doc, book, "wait00", "the wait was long"))
    assert read["text"][a["start"] : a["end"]] == a["quote"] == "the wait was long"
    assert (a["origin"], a["status"], a["codebook_revision"]) == ("human", "approved", 1)
    # UTF-16 offsets (off by one after the emoji) are refused, not stored.
    bad = {
        "codebook_id": book["id"],
        "code_id": "wait00",
        "start": a["start"] + 1,
        "end": a["end"] + 1,
        "quote": a["quote"],
    }
    r = client.post(f"{V1}/documents/{doc['id']}/annotations", json=bad)
    assert r.status_code == 422 and r.json()["code"] == "span_mismatch"

    # Same content is not duplicated; new content is a new version. Evidence does not move.
    assert _doc(client, pid)["id"] == doc["id"]
    v2 = _doc(client, pid, text="Corrected transcript. " + TEXT)
    assert (v2["version_number"], v2["parent_id"]) == (2, doc["id"])
    old = _ok(client.get(f"{V1}/documents/{doc['id']}"), 200)
    assert old["text"] == TEXT and old["is_latest"] is False
    assert [x["id"] for x in _ok(client.get(f"{V1}/documents/{doc['id']}/annotations"), 200)] == [
        a["id"]
    ]
    assert _ok(client.get(f"{V1}/documents/{v2['id']}/annotations"), 200) == []
    analysis = _ok(client.get(f"{V1}/codebooks/{book['id']}/analysis"), 200)
    assert analysis["approved_annotations"] == 0  # reported, not silently dropped
    assert analysis["excluded"]["approved_on_older_document_versions"] == 1

    # Tampered evidence is detected on export instead of being written out.
    with state.sessions() as s:
        row = s.get(QualAnnotation, a["id"])
        assert row is not None
        row.quote = "the wait was short"
        s.commit()
    r = client.get(f"{V1}/codebooks/{book['id']}/export")
    assert r.status_code == 422 and r.json()["code"] == "span_mismatch"
    with state.sessions() as s:
        stored = s.get(QualDocument, doc["id"])
        assert stored is not None
        art = s.get(Artifact, stored.artifact_id)
        assert art is not None and state.store.resolve(art.locator).read_bytes() == TEXT.encode()


def test_codebook_revisions_preserve_history(client: TestClient) -> None:
    pid = _project(client, "Codebook")
    doc, book = _doc(client, pid), _book(client, pid)
    a = _ok(_annotate(client, doc, book, "wait00", "wait"))
    url = f"{V1}/codebooks/{book['id']}/revisions"
    renamed = [CODES[0], {**CODES[1], "name": "Queueing"}, CODES[2]]
    r2 = _ok(
        client.post(
            url, json={"base_revision": 1, "snapshot": {"codes": renamed}, "note": "clearer"}
        )
    )
    assert r2["current_revision"] == 2 and r2["revisions"][1]["notes"] == [
        "renamed 'Waiting' → 'Queueing'"
    ]
    assert r2["revisions"][0]["snapshot"]["codes"][1]["name"] == "Waiting"  # revision 1 intact

    stale = client.post(url, json={"base_revision": 1, "snapshot": {"codes": CODES}})
    assert stale.status_code == 409 and stale.json()["code"] == "codebook_revision_conflict"
    deleted = client.post(url, json={"base_revision": 2, "snapshot": {"codes": renamed[:1]}})
    assert deleted.status_code == 422 and deleted.json()["code"] == "invalid_codebook"
    same = client.post(url, json={"base_revision": 2, "snapshot": {"codes": renamed}})
    assert same.status_code == 422 and same.json()["code"] == "codebook_unchanged"

    retired = [renamed[0], {**renamed[1], "retired": True}, renamed[2]]
    _ok(client.post(url, json={"base_revision": 2, "snapshot": {"codes": retired}}))
    refused = _annotate(client, doc, book, "wait00", "wait")
    assert refused.status_code == 422 and refused.json()["code"] == "invalid_code"
    kept = _ok(client.get(f"{V1}/documents/{doc['id']}/annotations"), 200)
    assert [(k["id"], k["codebook_revision"]) for k in kept] == [(a["id"], 1)]
    analysis = _ok(client.get(f"{V1}/codebooks/{book['id']}/analysis"), 200)
    assert analysis["excluded"]["approved_on_retired_codes"] == 1
    history = client.get(
        f"{V1}/codebooks/{book['id']}/export", params={"format": "codebook_json"}
    ).json()
    assert [r["number"] for r in history["revisions"]] == [1, 2, 3]


def test_suggestions_need_consent_and_never_count_until_approved(client: TestClient) -> None:
    pid = _project(client, "Suggestions")
    doc, book = _doc(client, pid), _book(client, pid)
    url = f"{V1}/documents/{doc['id']}/suggestions"
    no = client.post(url, json={"codebook_id": book["id"], "consent": False})
    assert no.status_code == 422 and no.json()["code"] == "consent_required"
    assert client.get(f"{V1}/documents/{doc['id']}/annotations").json() == []

    made = _ok(client.post(url, json={"codebook_id": book["id"], "consent": True}))
    assert {(s["origin"], s["status"]) for s in made} == {("machine", "suggested")}
    assert {s["quote"] for s in made} == {"wait", "price"}
    assert (
        _ok(client.post(url, json={"codebook_id": book["id"], "consent": True})) == []
    )  # no duplicates

    def approved_rows() -> list[dict[str, str]]:
        text = client.get(f"{V1}/codebooks/{book['id']}/export").text
        return list(csv.DictReader(io.StringIO(text)))

    analysis = _ok(client.get(f"{V1}/codebooks/{book['id']}/analysis"), 200)
    assert analysis["approved_annotations"] == 0 and analysis["matrix"] == [[0] * 3] * 3
    assert analysis["excluded"]["suggested_not_reviewed"] == 2
    assert approved_rows() == []

    by_quote = {s["quote"]: s for s in made}
    ok = _ok(
        client.post(
            f"{V1}/annotations/{by_quote['wait']['id']}/review",
            json={"status": "approved", "coder": "ada"},
        ),
        200,
    )
    assert (ok["status"], ok["origin"], ok["coder"]) == (
        "approved",
        "machine",
        "ada",
    )  # origin stays visible
    _ok(
        client.post(
            f"{V1}/annotations/{by_quote['price']['id']}/review", json={"status": "rejected"}
        ),
        200,
    )
    again = client.post(
        f"{V1}/annotations/{by_quote['price']['id']}/review", json={"status": "approved"}
    )
    assert again.status_code == 409 and again.json()["code"] == "invalid_transition"
    rows = approved_rows()
    assert [(r["quote"], r["origin"], r["status"]) for r in rows] == [
        ("wait", "machine", "approved")
    ]
    everything = client.get(f"{V1}/codebooks/{book['id']}/export", params={"include": "all"}).text
    assert len(list(csv.DictReader(io.StringIO(everything)))) == 2


def test_exports_match_annotations(client: TestClient) -> None:
    pid = _project(client, "Exports")
    doc, book = _doc(client, pid), _book(client, pid)
    made = [
        _ok(_annotate(client, doc, book, c, q))
        for c, q in (("svc000", "Kind staff 😀"), ("price0", "Café price"))
    ]
    data = client.get(
        f"{V1}/codebooks/{book['id']}/export", params={"format": "annotations_json"}
    ).json()
    for exported, a in zip(data["annotations"], made, strict=True):
        assert {
            k: exported[k] for k in ("id", "start", "end", "quote", "quote_sha256", "code_id")
        } == {k: a[k] for k in ("id", "start", "end", "quote", "quote_sha256", "code_id")}
        assert TEXT[exported["start"] : exported["end"]] == exported["quote"]
        assert exported["document_sha256"] == sha256_text(TEXT)
    # Retracting keeps the record but removes it from approved evidence.
    _ok(client.post(f"{V1}/annotations/{made[0]['id']}/review", json={"status": "retracted"}), 200)
    data = client.get(
        f"{V1}/codebooks/{book['id']}/export", params={"format": "annotations_json"}
    ).json()
    assert [a["id"] for a in data["annotations"]] == [made[1]["id"]]
    memo = _ok(
        client.post(
            f"{V1}/projects/{pid}/memos", json={"text": "Tone is warm", "document_id": doc["id"]}
        )
    )
    assert [m["id"] for m in client.get(f"{V1}/projects/{pid}/memos").json()] == [memo["id"]]
    missing = {"text": "x", "document_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12}
    assert client.post(f"{V1}/projects/{pid}/memos", json=missing).status_code == 404


def test_csv_transcripts_crosstab_and_mixed_join(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid = _project(client, "Mixed")
    rows = [
        "rid,region,answer",
        "1,north,The wait was long",
        "2,south,Fair price and no wait",
        "3,north,All good",
        "7,south,Long wait",
        "8,south,",
    ]
    f = tmp_path / "answers.csv"
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    ds = _import(
        client,
        runner,
        pid,
        f,
        "answers",
        types={"rid": "integer", "region": "string", "answer": "string"},
    )
    body = {
        "dataset_version_id": ds["latest_version"]["id"],
        "text_column": "answer",
        "id_column": "rid",
        "attribute_columns": ["region"],
    }
    url = f"{V1}/projects/{pid}/documents/from-dataset"
    rep = _ok(client.post(url, json=body))
    assert (rep["created"], rep["skipped_empty"]) == (4, 1)
    again = _ok(client.post(url, json=body))
    assert (again["created"], again["new_versions"], again["unchanged"]) == (0, 0, 4)

    book = _book(client, pid)
    docs = {
        d["external_id"]: d for d in client.get(f"{V1}/projects/{pid}/documents").json()["items"]
    }
    texts = {"1": "The wait was long", "2": "Fair price and no wait", "7": "Long wait"}
    for rid, text in texts.items():
        _ok(_annotate(client, docs[rid], book, "wait00", "wait", text=text))
    _ok(_annotate(client, docs["2"], book, "price0", "price", text=texts["2"]))
    out = _ok(
        client.get(f"{V1}/codebooks/{book['id']}/analysis", params={"attribute": "region"}), 200
    )
    assert [c["path"] for c in out["codes"]] == ["Service", "Service / Waiting", "Price"]
    assert out["matrix"] == [[0, 0, 0], [0, 3, 1], [0, 1, 1]]
    assert out["levels"] == ["north", "south"]
    assert out["crosstab"][1] == ["wait00", 1, 0.5, 2, 1.0]  # 1 of 2 north, 2 of 2 south

    g = tmp_path / "survey.csv"
    g.write_text("id,score\n1,3.5\n2,9\n3,8\n4,7\n", encoding="utf-8")
    survey = _import(client, runner, pid, g, "survey", types={"id": "integer", "score": "float"})
    join = {"dataset_version_id": survey["latest_version"]["id"], "key_column": "id"}
    mixed = _ok(client.post(f"{V1}/codebooks/{book['id']}/mixed-join", json=join))
    r = mixed["report"]
    assert (r["documents"], r["matched_documents"], r["unmatched_documents"]) == (4, 3, ["7"])
    assert (r["dataset_rows"], r["dataset_rows_without_documents"], r["output_rows"]) == (4, 1, 4)
    prev = client.get(f"{V1}/dataset-versions/{mixed['dataset_version_id']}/preview").json()
    assert prev["columns"] == [
        "id",
        "score",
        "code_service",
        "code_service_waiting",
        "code_price",
        "has_document",
    ]
    assert prev["rows"] == [
        [1, 3.5, 0, 1, 0, True],
        [2, 9.0, 0, 1, 1, True],
        [3, 8.0, 0, 0, 0, True],
        [4, 7.0, None, None, None, False],
    ]


def test_dataset_documents_stage_text_without_holding_the_write_lock(
    client: TestClient, runner: Runner, state: AppState, tmp_path: Path, monkeypatch: Any
) -> None:
    """Regression: 3,000 review rows held the SQLite write lock while every text blob was
    written, past the busy timeout, and the runner's lock wait was fatal. Blobs are now
    placed before the write transaction, so another writer can take the lock meanwhile."""
    if state.engine.dialect.name != "sqlite":
        pytest.skip("the write lock under test is SQLite's")
    pid = _project(client, "Lock")
    f = tmp_path / "reviews.csv"
    f.write_text(
        "rid,answer\n" + "".join(f"{i},Answer number {i}\n" for i in range(1, 41)),
        encoding="utf-8",
    )
    ds = _import(client, runner, pid, f, "reviews", types={"rid": "integer", "answer": "string"})
    db = state.engine.url.database
    assert db is not None
    free: list[bool] = []
    original = type(state.store).commit_file

    def probe(store: Any, src: Path) -> Any:
        con = sqlite3.connect(db, timeout=0, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
            free.append(True)
        except sqlite3.OperationalError:
            free.append(False)
        finally:
            con.close()
        return original(store, src)

    monkeypatch.setattr(type(state.store), "commit_file", probe)
    body = {
        "dataset_version_id": ds["latest_version"]["id"],
        "text_column": "answer",
        "id_column": "rid",
    }
    rep = _ok(client.post(f"{V1}/projects/{pid}/documents/from-dataset", json=body))
    assert rep["created"] == 40
    assert free and all(free), "a text blob was written while the write lock was held"
    page = client.get(f"{V1}/projects/{pid}/documents", params={"limit": 100}).json()
    assert page["total"] == 40
