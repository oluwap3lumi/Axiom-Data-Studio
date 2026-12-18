"""Decision brief export: a self-contained HTML page built only from the stored, hashed brief
content (no scripts or external resources; all text escaped)."""

from __future__ import annotations

import html
from typing import Any


def _fmt(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.6g}"
    return str(v)


def _table(header: list[str], rows: list[list[Any]]) -> str:
    e = html.escape
    head = "".join(f"<th scope='col'>{e(h)}</th>" for h in header)
    body = "".join("<tr>" + "".join(f"<td>{e(_fmt(c))}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _option(o: dict[str, Any]) -> str:
    rows = [[d["description"] or d["name"], d["value"], d["unit"]] for d in o.get("decision", [])]
    meta = (
        f"<p>Status <strong>{html.escape(str(o['status']))}</strong>; objective {html.escape(_fmt(o['objective']))}"
        + (f"; gap {html.escape(_fmt(o['gap']))}" if o.get("gap") is not None else "")
        + f". Binding constraints: {html.escape(', '.join(o.get('binding_constraints', [])) or 'none')}.</p>"
    )
    return meta + (
        _table(["decision", "value", "unit"], rows)
        if rows
        else "<p>All decision variables are zero.</p>"
    )


def brief_html(brief: dict[str, Any]) -> str:
    e = html.escape
    c = brief["content"]
    parts = [
        f"<p class='status'>Status: <strong>{e(brief['status'])}</strong>"
        + (
            f" by {e(str(brief['decided_by']))} on {e(str(brief['decided_at']))}"
            if brief.get("decided_by")
            else ""
        )
        + "</p>",
        f"<p class='note'>{e(c['statement'])}</p>",
        f"<h2>Problem</h2><p>{e(c['problem'])}</p>",
        f"<h2>Objective</h2><p>{e(c['objective']['sense'])}imise {e(c['objective']['description'] or 'the objective')}"
        + (f" ({e(c['objective']['unit'])})" if c["objective"]["unit"] else "")
        + "</p>",
        "<h2>Constraints</h2>"
        + _table(
            ["constraint", "", "limit", "unit", "description"],
            [[k["name"], k["op"], k["rhs"], k["unit"], k["description"]] for k in c["constraints"]],
        ),
        "<h2>Recommended option</h2>" + _option(c["recommended"]),
    ]
    for i, alt in enumerate(c.get("alternatives", []), 1):
        parts.append(f"<h2>Alternative {i}: {e(alt['label'])}</h2>" + _option(alt))
    u = c.get("uncertainty")
    if u:
        o = u["objective"]
        parts.append(
            "<h2>Uncertainty</h2>"
            + f"<p>Monte Carlo ({e(u['mode'])}, {u['samples']:,} samples, seed {u['seed']}): mean {e(_fmt(o['mean']))} (Monte Carlo SE {e(_fmt(o['mc_se_mean']))}), 5th–95th percentile {e(_fmt(o['p05']))} to {e(_fmt(o['p95']))}. These follow from the stated input distributions; they are not guarantees.</p>"
            + (
                _table(
                    ["constraint", "P(violated)", "95% CI low", "95% CI high"],
                    [
                        [v["constraint"], v["probability"], v["ci_low"], v["ci_high"]]
                        for v in u["constraint_violation"]
                    ],
                )
                if u["constraint_violation"]
                else ""
            )
        )
    parts.append(
        "<h2>Assumptions</h2><ul>" + "".join(f"<li>{e(a)}</li>" for a in c["assumptions"]) + "</ul>"
    )
    parts.append(
        "<h2>Risks</h2>"
        + (
            "<ul>" + "".join(f"<li>{e(r)}</li>" for r in c["risks"]) + "</ul>"
            if c["risks"]
            else "<p>None recorded.</p>"
        )
    )
    if c["evidence"]:
        parts.append(
            "<h2>Evidence</h2>"
            + _table(
                ["kind", "reference", "note"],
                [[v["kind"], v.get("ref_id"), v.get("note")] for v in c["evidence"]],
            )
        )
    rec = c["recommended"]
    parts.append(
        "<h2>Provenance</h2>"
        + _table(
            ["item", "value"],
            [
                ["model", f"{c['model']['name']} revision {c['model']['revision']}"],
                ["model sha256", c["model"]["sha256"]],
                ["recommended run", rec["run_id"]],
                ["solver", rec["solver"]],
                ["environment hash", rec["environment_hash"]],
                ["brief content sha256", brief["content_sha256"]],
                ["brief id", brief["id"]],
            ],
        )
    )
    if brief.get("decision_note"):
        parts.append(f"<h2>Decision note</h2><p>{e(brief['decision_note'])}</p>")
    style = (
        "body{font-family:system-ui,sans-serif;max-width:980px;margin:2rem auto;padding:0 1rem;color:#1b1f24}"
        "table{border-collapse:collapse;margin:.5rem 0;font-size:13px}td,th{border:1px solid #d0d7de;padding:4px 8px;text-align:left}"
        "th{background:#f3f5f7}.note{color:#57606a;font-size:13px}.status{font-size:15px}"
    )
    return (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>{e(brief['title'])}</title><style>{style}</style></head>"
        f"<body><h1>{e(brief['title'])}</h1>{''.join(parts)}</body></html>"
    )
