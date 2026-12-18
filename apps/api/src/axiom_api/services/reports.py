"""Reports from real artifacts (P7.2).

A report definition is an ordered list of sections. Data sections point at stored results
(statistical analyses, model versions, decision runs, workflow node outputs); text sections
are the author's own words and are labelled as such. Rendering reads the stored artifacts
only — nothing is recomputed — and turns every number it shows into a *claim*:

    {"label": ..., "value": ..., "evidence": "E2", "pointer": "/result/estimates/0/value"}

Each evidence entry records the artifact id, its sha256, the method (id and version, or the
node type and version, or the solver) and the dataset versions and run behind it. JSON
pointers address values inside JSON artifacts; ``table:<row>/<column>`` addresses a cell of a
Parquet output. ``verify`` re-opens every cited artifact, re-checks its hash and confirms each
claimed value is what the artifact holds.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import html
import io
import json
import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from axiom_api.errors import not_found
from axiom_api.persistence.models import (
    AnalysisResult,
    Artifact,
    DecisionRun,
    ModelVersion,
    NodeRun,
    Run,
)
from axiom_engine.contracts.schema import quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.reporting.exports import safe_cell
from axiom_engine.storage.local import LocalArtifactStore

MAX_TABLE_ROWS = 50
MAX_SECTIONS = 50


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChartSpec(_Strict):
    table: str = Field(min_length=1, max_length=64)
    label_column: str = Field(min_length=1, max_length=128)
    value_column: str = Field(min_length=1, max_length=128)


class TextSection(_Strict):
    kind: Literal["text"]
    heading: str = Field("", max_length=200)
    body: str = Field(min_length=1, max_length=20_000)


class AnalysisSection(_Strict):
    kind: Literal["analysis_result"]
    ref_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    heading: str = Field("", max_length=200)
    tables: list[str] = Field(default_factory=list, max_length=10)
    chart: ChartSpec | None = None


class ModelSection(_Strict):
    kind: Literal["model_version"]
    ref_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    heading: str = Field("", max_length=200)


class DecisionSection(_Strict):
    kind: Literal["decision_run"]
    ref_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    heading: str = Field("", max_length=200)


class NodeOutputSection(_Strict):
    kind: Literal["workflow_output"]
    ref_id: str = Field(pattern=r"^[0-9a-f-]{36}$", description="Node run id")
    port: str = Field("table", max_length=64)
    heading: str = Field("", max_length=200)
    rows: int = Field(20, ge=1, le=MAX_TABLE_ROWS)
    chart: ChartSpec | None = Field(None, description="table is ignored (the output itself)")


Section = Annotated[
    TextSection | AnalysisSection | ModelSection | DecisionSection | NodeOutputSection,
    Field(discriminator="kind"),
]


class ReportDefinition(_Strict):
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field("", max_length=5000, description="Author's summary (not evidence)")
    sections: list[Section] = Field(min_length=1, max_length=MAX_SECTIONS)


# --- rendering ----------------------------------------------------------------------------
class _Builder:
    def __init__(self, session: Session, store: LocalArtifactStore, project_id: str) -> None:
        self.session, self.store, self.project_id = session, store, project_id
        self.evidence: list[dict[str, Any]] = []
        self._by_artifact: dict[str, str] = {}

    def cite(
        self, art: Artifact, *, method: str, source: str, datasets: list[str], run_id: str | None
    ) -> str:
        if art.project_id != self.project_id:
            raise EngineError("invalid_section", "A section refers to another project's data.")
        if art.id in self._by_artifact:
            return self._by_artifact[art.id]
        if not self.store.verify(art.locator, art.digest):
            raise EngineError(
                "artifact_corrupt",
                f"Artifact {art.id[:8]} failed checksum verification; it cannot be cited.",
            )
        eid = f"E{len(self.evidence) + 1}"
        self._by_artifact[art.id] = eid
        self.evidence.append(
            {
                "id": eid,
                "artifact_id": art.id,
                "sha256": art.digest,
                "media_type": art.media_type,
                "kind": art.kind,
                "method": method,
                "source": source,
                "dataset_versions": sorted(set(datasets)),
                "run_id": run_id,
            }
        )
        return eid

    def artifact(self, artifact_id: str) -> Artifact:
        art = self.session.get(Artifact, artifact_id)
        if art is None:
            raise not_found("artifact")
        return art

    def json_of(self, art: Artifact) -> Any:
        return json.loads(self.store.resolve(art.locator).read_text(encoding="utf-8"))


def _claim(
    label: str, value: Any, eid: str, pointer: str, unit: str | None = None
) -> dict[str, Any]:
    return {"label": label, "value": value, "unit": unit, "evidence": eid, "pointer": pointer}


def _table_claims(
    name: str, table: dict[str, Any], index: int, eid: str, prefix: str
) -> dict[str, Any]:
    rows = table["rows"][:MAX_TABLE_ROWS]
    return {
        "name": name,
        "columns": table["columns"],
        "rows": [
            [
                {"value": v, "evidence": eid, "pointer": f"{prefix}/tables/{index}/rows/{r}/{c}"}
                for c, v in enumerate(row)
            ]
            for r, row in enumerate(rows)
        ],
        "note": table.get("note"),
        "truncated": len(table["rows"]) > MAX_TABLE_ROWS,
    }


def _chart(table: dict[str, Any], spec: ChartSpec) -> dict[str, Any] | None:
    cols = table["columns"]
    if spec.label_column not in cols or spec.value_column not in cols:
        raise EngineError(
            "invalid_chart", f"Chart columns must be in table '{table['name']}': {cols}."
        )
    li, vi = cols.index(spec.label_column), cols.index(spec.value_column)
    bars = []
    for row in table["rows"]:
        v = row[vi]["value"]
        if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v):
            bars.append(
                {
                    "label": str(row[li]["value"]),
                    "value": v,
                    "evidence": row[vi]["evidence"],
                    "pointer": row[vi]["pointer"],
                }
            )
    return (
        {"title": f"{spec.value_column} by {spec.label_column}", "bars": bars[:30]}
        if bars
        else None
    )


def _analysis(b: _Builder, s: AnalysisSection) -> dict[str, Any]:
    rec = b.session.get(AnalysisResult, s.ref_id)
    if rec is None or rec.project_id != b.project_id:
        raise not_found("analysis result")
    art = b.artifact(rec.artifact_id)
    env = b.json_of(art)
    eid = b.cite(
        art,
        method=f"{rec.method_id} v{rec.method_version}",
        source=rec.title,
        datasets=[rec.dataset_version_id],
        run_id=rec.run_id,
    )
    r = env["result"]
    claims = []
    for i, e in enumerate(r.get("estimates", [])):
        claims.append(
            _claim(e["name"], e["value"], eid, f"/result/estimates/{i}/value", e.get("unit"))
        )
        if e.get("ci_low") is not None:
            claims.append(
                _claim(
                    f"{e['name']}: {round(100 * (e.get('ci_level') or 0.95))}% CI lower",
                    e["ci_low"],
                    eid,
                    f"/result/estimates/{i}/ci_low",
                )
            )
            claims.append(
                _claim(
                    f"{e['name']}: {round(100 * (e.get('ci_level') or 0.95))}% CI upper",
                    e["ci_high"],
                    eid,
                    f"/result/estimates/{i}/ci_high",
                )
            )
    for i, t in enumerate(r.get("tests", [])):
        claims.append(
            _claim(f"{t['name']}: statistic", t["statistic"], eid, f"/result/tests/{i}/statistic")
        )
        if t.get("p_value") is not None:
            claims.append(
                _claim(f"{t['name']}: p-value", t["p_value"], eid, f"/result/tests/{i}/p_value")
            )
    for i, e in enumerate(r.get("effect_sizes", [])):
        claims.append(_claim(e["name"], e["value"], eid, f"/result/effect_sizes/{i}/value"))
    names = [t["name"] for t in r.get("tables", [])]
    unknown = sorted(set(s.tables) - set(names))
    if unknown:
        raise EngineError(
            "invalid_section", f"The analysis has no table {unknown[0]!r}; it has {names}."
        )
    tables = [
        _table_claims(t["name"], t, i, eid, "/result")
        for i, t in enumerate(r.get("tables", []))
        if t["name"] in s.tables
    ]
    chart = None
    if s.chart:
        src = next((t for t in tables if t["name"] == s.chart.table), None)
        if src is None:
            raise EngineError("invalid_chart", "Chart tables must also be listed in tables.")
        chart = _chart(src, s.chart)
    return {
        "kind": s.kind,
        "heading": s.heading or rec.title,
        "evidence": eid,
        "status": env.get("status"),
        "claims": claims,
        "tables": tables,
        "chart": chart,
        "interpretation": r.get("interpretation", []),
        "assumptions": env.get("assumptions", []),
        "limitations": env.get("limitations", []),
    }


def _model(b: _Builder, s: ModelSection) -> dict[str, Any]:
    mv = b.session.get(ModelVersion, s.ref_id)
    if mv is None or mv.project_id != b.project_id:
        raise not_found("model")
    art = b.artifact(mv.envelope_artifact_id)
    env = b.json_of(art)
    r = env["result"]
    eid = b.cite(
        art,
        method=f"ml.{mv.task} ({env['method']['library']}), engine v{mv.engine_version}",
        source=mv.name,
        datasets=[mv.dataset_version_id],
        run_id=mv.run_id,
    )
    claims = []
    held = "backtest" if mv.task == "forecast" else "held-out test"
    for i, c in enumerate(r["candidates"]):
        if c.get("failed_reason"):
            continue
        for j, m in enumerate(c["test"]):
            if m["value"] is not None:
                tag = (
                    " (selected)" if c["selected"] else (" (baseline)" if c["is_baseline"] else "")
                )
                claims.append(
                    _claim(
                        f"{c['title']}{tag}: {held} {m['name']}",
                        m["value"],
                        eid,
                        f"/result/candidates/{i}/test/{j}/value",
                    )
                )
    return {
        "kind": s.kind,
        "heading": s.heading or mv.name,
        "evidence": eid,
        "status": env.get("status"),
        "claims": claims,
        "tables": [],
        "chart": None,
        "interpretation": r.get("interpretation", []),
        "assumptions": [],
        "limitations": r["model_card"]["limitations"],
    }


def _decision(b: _Builder, s: DecisionSection) -> dict[str, Any]:
    dr = b.session.get(DecisionRun, s.ref_id)
    if dr is None or dr.project_id != b.project_id:
        raise not_found("decision run")
    art = b.artifact(dr.artifact_id)
    env = b.json_of(art)
    method = f"decision {env['kind']} on model revision {env['model']['revision']} ({env['model']['sha256'][:19]}…)"
    claims, notes = [], []
    if env.get("solve"):
        sv = env["solve"]
        method += f", {sv['solver']}"
        notes = [f"Solver status: {sv['status']}.", *sv.get("notes", [])]
        if sv["recommendation_allowed"]:
            claims.append(
                _claim("Objective value", sv["objective_value"], "", "/solve/objective_value")
            )
            claims += [
                _claim(
                    v["description"] or v["name"],
                    v["value"],
                    "",
                    f"/solve/variables/{i}/value",
                    v["unit"],
                )
                for i, v in enumerate(sv["variables"])
            ]
    elif env.get("monte_carlo"):
        mc = env["monte_carlo"]
        notes = [
            f"{mc['samples']:,} draws, seed {mc['seed']}; results follow from the stated distributions."
        ]
        for k in ("mean", "sd", "p05", "p50", "p95"):
            if mc["objective"][k] is not None:
                claims.append(
                    _claim(f"Objective {k}", mc["objective"][k], "", f"/monte_carlo/objective/{k}")
                )
        claims += [
            _claim(
                f"P(violate {v['constraint']})",
                v["probability"],
                "",
                f"/monte_carlo/constraint_violation/{i}/probability",
            )
            for i, v in enumerate(mc["constraint_violation"])
        ]
    elif env.get("sweep"):
        claims = [
            _claim(
                f"Optimal objective at {p['value']}", p["objective"], "", f"/sweep/{i}/objective"
            )
            for i, p in enumerate(env["sweep"])
            if p["objective"] is not None
        ]
    elif env.get("scenarios"):
        claims = [
            _claim(
                f"Scenario {x['name']}: objective",
                x["result"]["objective_value"],
                "",
                f"/scenarios/{i}/result/objective_value",
            )
            for i, x in enumerate(env["scenarios"])
            if x["result"]["objective_value"] is not None
        ]
    run = b.session.get(Run, dr.run_id)
    eid = b.cite(art, method=method, source=dr.label, datasets=[], run_id=run.id if run else None)
    for c in claims:
        c["evidence"] = eid
    return {
        "kind": s.kind,
        "heading": s.heading or dr.label,
        "evidence": eid,
        "status": env["status"],
        "claims": claims,
        "tables": [],
        "chart": None,
        "interpretation": notes,
        "assumptions": [],
        "limitations": [],
    }


def _node_output(b: _Builder, s: NodeOutputSection) -> dict[str, Any]:
    import duckdb  # noqa: PLC0415

    nr = b.session.get(NodeRun, s.ref_id)
    if nr is None:
        raise not_found("node run")
    out = next((o for o in nr.outputs if o.get("port") == s.port), None)
    if out is None or out.get("port_type") != "table":
        raise EngineError("invalid_section", f"Node {nr.node_id} has no table output {s.port!r}.")
    art = b.artifact(str(out["artifact_id"]))
    run = b.session.get(Run, nr.run_id)
    sources = (
        sorted(
            {
                str(v.get("dataset_version_id"))
                for v in ((run.input_manifest or {}).get("sources") or {}).values()
                if isinstance(v, dict) and v.get("dataset_version_id")
            }
        )
        if run
        else []
    )
    eid = b.cite(
        art,
        method=f"node {nr.node_type} v{nr.node_version}",
        source=f"workflow node {nr.node_id}",
        datasets=sources,
        run_id=nr.run_id,
    )
    con = duckdb.connect()
    try:
        cur = con.execute(
            f"SELECT * FROM read_parquet({quote_literal(str(b.store.resolve(art.locator)))}) LIMIT {s.rows + 1}"
        )
        cols = [d[0] for d in cur.description]
        raw = cur.fetchall()
    finally:
        con.close()
    rows = [
        [
            {"value": _jsonable(v), "evidence": eid, "pointer": f"table:{r}/{cols[c]}"}
            for c, v in enumerate(row)
        ]
        for r, row in enumerate(raw[: s.rows])
    ]
    table = {
        "name": nr.node_id,
        "columns": cols,
        "rows": rows,
        "note": f"First {min(len(raw), s.rows)} of {out.get('row_count', '?')} rows.",
        "truncated": len(raw) > s.rows,
    }
    chart = _chart(table, s.chart.model_copy(update={"table": nr.node_id})) if s.chart else None
    return {
        "kind": s.kind,
        "heading": s.heading or f"Output of {nr.node_id}",
        "evidence": eid,
        "status": nr.status,
        "claims": [],
        "tables": [table],
        "chart": chart,
        "interpretation": [],
        "assumptions": [],
        "limitations": [],
    }


def _jsonable(v: Any) -> Any:
    from decimal import Decimal  # noqa: PLC0415

    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dt.date | dt.datetime):
        return v.isoformat()
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def render(
    session: Session,
    store: LocalArtifactStore,
    project_id: str,
    definition: ReportDefinition,
    *,
    render_id: str,
    report_id: str,
) -> dict[str, Any]:
    b = _Builder(session, store, project_id)
    sections = []
    for s in definition.sections:
        if isinstance(s, TextSection):
            sections.append(
                {"kind": "text", "heading": s.heading, "body": s.body, "author_text": True}
            )
        elif isinstance(s, AnalysisSection):
            sections.append(_analysis(b, s))
        elif isinstance(s, ModelSection):
            sections.append(_model(b, s))
        elif isinstance(s, DecisionSection):
            sections.append(_decision(b, s))
        else:
            sections.append(_node_output(b, s))
    return {
        "kind": "axiom.report",
        "schema_version": 1,
        "report_id": report_id,
        "render_id": render_id,
        "title": definition.title,
        "summary": definition.summary,
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "sections": sections,
        "evidence": b.evidence,
        "statement": "Every number in this report is quoted from a stored, checksummed artifact (see Evidence). Author text sections are the author's own words. Nothing was recomputed.",
    }


# --- verification -------------------------------------------------------------------------
def _resolve_pointer(doc: Any, pointer: str) -> Any:
    cur = doc
    for raw in pointer.lstrip("/").split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


def _cells(report: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for sec in report["sections"]:
        out += sec.get("claims", [])
        for t in sec.get("tables", []):
            out += [cell for row in t["rows"] for cell in row]
        if sec.get("chart"):
            out += sec["chart"]["bars"]
    return out


def verify(session: Session, store: LocalArtifactStore, report: dict[str, Any]) -> dict[str, Any]:
    """Re-open every cited artifact, check its hash, and check every claimed value."""
    import duckdb  # noqa: PLC0415

    evidence = {e["id"]: e for e in report["evidence"]}
    docs: dict[str, Any] = {}
    failures: list[str] = []
    checked = 0
    for e in evidence.values():
        art = session.get(Artifact, e["artifact_id"])
        if art is None or art.digest != e["sha256"] or not store.verify(art.locator, art.digest):
            failures.append(f"{e['id']}: artifact missing or its sha256 changed")
            continue
        path = store.resolve(art.locator)
        docs[e["id"]] = (
            ("parquet", path)
            if art.media_type == "application/vnd.apache.parquet"
            else ("json", json.loads(path.read_text(encoding="utf-8")))
        )
    for cell in _cells(report):
        eid = cell["evidence"]
        if eid not in docs:
            failures.append(f"claim cites unknown or failed evidence {eid}")
            continue
        kind, doc = docs[eid]
        try:
            if kind == "json":
                actual = _resolve_pointer(doc, cell["pointer"])
            else:
                row, col = cell["pointer"].removeprefix("table:").split("/", 1)
                con = duckdb.connect()
                try:
                    actual = _jsonable(
                        con.execute(
                            f'SELECT "{col.replace(chr(34), chr(34) * 2)}" FROM read_parquet({quote_literal(str(doc))}) LIMIT 1 OFFSET {int(row)}'
                        ).fetchall()[0][0]
                    )
                finally:
                    con.close()
        except (KeyError, IndexError, ValueError, TypeError) as exc:
            failures.append(f"{eid} {cell['pointer']}: cannot resolve ({type(exc).__name__})")
            continue
        checked += 1
        if actual != cell["value"]:
            failures.append(
                f"{eid} {cell['pointer']}: report says {cell['value']!r}, artifact holds {actual!r}"
            )
    return {
        "verified": not failures,
        "claims_checked": checked,
        "evidence_checked": len(docs),
        "failures": failures[:100],
    }


# --- exports -------------------------------------------------------------------------------
def _fmt(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.6g}"
    return str(v)


def to_csv(report: dict[str, Any]) -> str:
    ev = {e["id"]: e for e in report["evidence"]}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(
        [
            "section",
            "claim",
            "value",
            "unit",
            "evidence",
            "artifact_id",
            "artifact_sha256",
            "pointer",
            "method",
        ]
    )
    for sec in report["sections"]:
        for c in sec.get("claims", []):
            e = ev[c["evidence"]]
            w.writerow(
                [
                    safe_cell(v)
                    for v in (
                        sec["heading"],
                        c["label"],
                        c["value"],
                        c.get("unit") or "",
                        c["evidence"],
                        e["artifact_id"],
                        e["sha256"],
                        c["pointer"],
                        e["method"],
                    )
                ]
            )
    return buf.getvalue()


def _svg_bars(chart: dict[str, Any]) -> str:
    e = html.escape
    bars = chart["bars"]
    vmax = max(abs(b["value"]) for b in bars) or 1.0
    h, row, left, width = 22 * len(bars) + 10, 22, 160, 360
    parts = [
        f"<svg role='img' aria-label='{e(chart['title'])}' width='{left + width + 120}' height='{h}' viewBox='0 0 {left + width + 120} {h}' xmlns='http://www.w3.org/2000/svg'>"
    ]
    for i, b in enumerate(bars):
        y = 5 + i * row
        w = abs(b["value"]) / vmax * width
        parts.append(
            f"<text x='{left - 6}' y='{y + 14}' text-anchor='end' font-size='12' fill='#1b1f24'>{e(b['label'][:24])}</text>"
        )
        parts.append(
            f"<rect x='{left}' y='{y + 3}' width='{w:.1f}' height='14' rx='3' fill='#0f766e'/>"
        )
        parts.append(
            f"<text x='{left + w + 6:.1f}' y='{y + 14}' font-size='12' fill='#1b1f24'>{e(_fmt(b['value']))} [{e(b['evidence'])}]</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def to_html(report: dict[str, Any]) -> str:
    e = html.escape

    def ref(eid: str) -> str:
        return f"<sup><a href='#{e(eid)}'>[{e(eid)}]</a></sup>"

    parts = [f"<p class='note'>{e(report['statement'])}</p>"]
    if report["summary"]:
        parts.append(
            f"<section><h2>Summary <span class='tag'>author text</span></h2>{''.join(f'<p>{e(p)}</p>' for p in report['summary'].split(chr(10)) if p.strip())}</section>"
        )
    for sec in report["sections"]:
        if sec["kind"] == "text":
            parts.append(
                f"<section><h2>{e(sec['heading'] or 'Note')} <span class='tag'>author text</span></h2>{''.join(f'<p>{e(p)}</p>' for p in sec['body'].split(chr(10)) if p.strip())}</section>"
            )
            continue
        body = [
            f"<p class='meta'>Status: {e(str(sec['status']))} · evidence {ref(sec['evidence'])}</p>"
        ]
        if sec["claims"]:
            body.append(
                "<table><thead><tr><th scope='col'>quantity</th><th scope='col'>value</th><th scope='col'>source</th></tr></thead><tbody>"
                + "".join(
                    f"<tr><td>{e(c['label'])}</td><td>{e(_fmt(c['value']))}{(' ' + e(c['unit'])) if c.get('unit') else ''}</td><td>{ref(c['evidence'])}</td></tr>"
                    for c in sec["claims"]
                )
                + "</tbody></table>"
            )
        for t in sec["tables"]:
            head = "".join(f"<th scope='col'>{e(str(c))}</th>" for c in t["columns"])
            rows = "".join(
                "<tr>" + "".join(f"<td>{e(_fmt(cell['value']))}</td>" for cell in row) + "</tr>"
                for row in t["rows"]
            )
            body.append(
                f"<h3>{e(t['name'])} {ref(sec['evidence'])}</h3><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>"
                + (f"<p class='note'>{e(t['note'])}</p>" if t.get("note") else "")
            )
        if sec.get("chart"):
            body.append(f"<h3>{e(sec['chart']['title'])}</h3>{_svg_bars(sec['chart'])}")
        if sec["interpretation"]:
            body.append(
                "<ul>" + "".join(f"<li>{e(x)}</li>" for x in sec["interpretation"]) + "</ul>"
            )
        lim = [*sec["assumptions"], *sec["limitations"]]
        if lim:
            body.append(
                "<details><summary>Assumptions and limitations</summary><ul>"
                + "".join(f"<li>{e(x)}</li>" for x in lim)
                + "</ul></details>"
            )
        parts.append(f"<section><h2>{e(sec['heading'])}</h2>{''.join(body)}</section>")
    rows = "".join(
        f"<tr id='{e(x['id'])}'><td>{e(x['id'])}</td><td>{e(x['source'])}</td><td>{e(x['method'])}</td><td>{e(', '.join(x['dataset_versions']) or '—')}</td><td>{e(x['artifact_id'])}</td><td><code>{e(x['sha256'])}</code></td><td>{e(x['run_id'] or '—')}</td></tr>"
        for x in report["evidence"]
    )
    parts.append(
        f"<section><h2>Evidence</h2><table><thead><tr><th scope='col'>id</th><th scope='col'>source</th><th scope='col'>method</th><th scope='col'>dataset versions</th><th scope='col'>artifact</th><th scope='col'>sha256</th><th scope='col'>run</th></tr></thead><tbody>{rows}</tbody></table></section>"
    )
    style = "body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1b1f24}table{border-collapse:collapse;margin:.5rem 0;font-size:13px}td,th{border:1px solid #d0d7de;padding:4px 8px;text-align:left;vertical-align:top}th{background:#f3f5f7}.note,.meta{color:#57606a;font-size:12px}.tag{font-size:11px;font-weight:normal;color:#57606a;border:1px solid #d0d7de;border-radius:4px;padding:0 4px}code{font-size:11px}"
    return f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>{e(report['title'])}</title><style>{style}</style></head><body><h1>{e(report['title'])}</h1><p class='meta'>Generated {e(report['generated_at'])} · render {e(report['render_id'])}</p>{''.join(parts)}</body></html>"


def content_hash(report: dict[str, Any]) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(report, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    )
