"""Exports of a statistical result: one table as CSV (spreadsheet-formula safe) and a
self-contained HTML report (no scripts or external resources; all text escaped).

Exports contain only what the stored envelope contains — no recomputation — so an export is
always consistent with the recorded result and its provenance.
"""

from __future__ import annotations

import html
import json
from typing import Any

from axiom_engine.contracts.stats import StatEnvelope
from axiom_engine.errors import EngineError
from axiom_engine.reporting.exports import _csv, safe_cell

MAX_HTML_ROWS = 500


def table_csv(env: StatEnvelope, name: str) -> str:
    for t in env.result.tables:
        if t.name == name:
            return _csv(
                t.columns, ([safe_cell(v, numeric_text=True) for v in row] for row in t.rows)
            )
    raise EngineError("unknown_table", f"The result has no table '{name[:64]}'.")


def summary_csv(env: StatEnvelope) -> str:
    """Tests, estimates and effect sizes as one long table."""
    r = env.result
    rows: list[list[Any]] = []
    for t in r.tests:
        rows.append(
            [
                "test",
                t.name,
                t.statistic,
                t.df,
                t.df2,
                t.p_value,
                None,
                None,
                None,
                t.undefined_reason,
            ]
        )
    for e in r.estimates:
        rows.append(
            [
                "estimate",
                e.name,
                e.value,
                None,
                None,
                None,
                e.ci_low,
                e.ci_high,
                e.unit,
                e.undefined_reason,
            ]
        )
    for es in r.effect_sizes:
        rows.append(
            [
                "effect_size",
                es.name,
                es.value,
                None,
                None,
                None,
                es.ci_low,
                es.ci_high,
                es.definition,
                es.undefined_reason,
            ]
        )
    return _csv(
        [
            "kind",
            "name",
            "value",
            "df",
            "df2",
            "p_value",
            "ci_low",
            "ci_high",
            "unit_or_definition",
            "undefined_reason",
        ],
        ([safe_cell(v) for v in row] for row in rows),
    )


def _fmt(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def result_html(env: StatEnvelope, *, title: str, dataset: str | None = None) -> str:
    e = html.escape
    r = env.result
    parts: list[str] = []

    def section(heading: str, body: str) -> None:
        parts.append(f"<section><h2>{e(heading)}</h2>{body}</section>")

    def table(columns: list[str], rows: list[list[Any]], note: str | None = None) -> str:
        head = "".join(f"<th scope='col'>{e(str(c))}</th>" for c in columns)
        body = "".join(
            "<tr>" + "".join(f"<td>{e(_fmt(v))}</td>" for v in row) + "</tr>"
            for row in rows[:MAX_HTML_ROWS]
        )
        extra = f"<p class='note'>{e(note)}</p>" if note else ""
        more = (
            f"<p class='note'>Showing {MAX_HTML_ROWS} of {len(rows)} rows.</p>"
            if len(rows) > MAX_HTML_ROWS
            else ""
        )
        return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{extra}{more}"

    status = env.status.value.replace("_", " ")
    meta: list[list[Any]] = [
        ["Method", f"{env.method.id} v{env.method.version}"],
        ["Status", status],
        ["Dataset", dataset or "—"],
        ["Input digest", env.inputs[0].artifact_digest if env.inputs else "—"],
        ["Rows / used", f"{r.sample.n_rows} / {r.sample.n_used}"],
        ["Libraries", env.method.library_version],
        ["Environment hash", env.provenance.environment_hash],
        ["Seed", env.provenance.seed],
        ["Run", env.provenance.run_id],
    ]
    section("Summary", table(["", ""], meta) + "".join(f"<p>{e(s)}</p>" for s in r.interpretation))
    if r.hypotheses:
        section(
            "Hypotheses",
            f"<p>H0: {e(r.hypotheses.null)}<br>H1: {e(r.hypotheses.alternative)} ({e(r.hypotheses.tail)}); α = {e(_fmt(r.alpha))}</p>",
        )
    if r.tests:
        section(
            "Tests",
            table(
                ["test", "statistic", "df", "df2", "p", "p adjusted", "exact", "undefined reason"],
                [
                    [
                        t.name,
                        t.statistic,
                        t.df,
                        t.df2,
                        t.p_value,
                        t.p_adjusted,
                        t.exact,
                        t.undefined_reason,
                    ]
                    for t in r.tests
                ],
            ),
        )
    if r.estimates:
        section(
            "Estimates",
            table(
                [
                    "estimate",
                    "value",
                    "SE",
                    "CI low",
                    "CI high",
                    "level",
                    "method",
                    "unit",
                    "undefined reason",
                ],
                [
                    [
                        x.name,
                        x.value,
                        x.se,
                        x.ci_low,
                        x.ci_high,
                        x.ci_level,
                        x.ci_method,
                        x.unit,
                        x.undefined_reason,
                    ]
                    for x in r.estimates
                ],
            ),
        )
    if r.effect_sizes:
        section(
            "Effect sizes",
            table(
                ["effect size", "value", "CI low", "CI high", "definition", "undefined reason"],
                [
                    [x.name, x.value, x.ci_low, x.ci_high, x.definition, x.undefined_reason]
                    for x in r.effect_sizes
                ],
            ),
        )
    if r.assumption_checks:
        section(
            "Assumption checks",
            table(
                ["assumption", "method", "statistic", "p", "finding", "note"],
                [
                    [
                        c.assumption_id,
                        c.method,
                        c.statistic,
                        c.p_value,
                        c.finding.replace("_", " "),
                        c.note,
                    ]
                    for c in r.assumption_checks
                ],
            ),
        )
    for t in r.tables:
        section(f"Table: {t.name}", table(t.columns, t.rows, t.note))
    excl: list[list[Any]] = [[x.reason, x.count] for x in r.sample.exclusions]
    section(
        "Data used",
        f"<p>{e(r.sample.missing_policy)}</p>"
        + (table(["excluded because", "rows"], excl) if excl else "<p>No rows excluded.</p>"),
    )
    section(
        "Assumptions and limitations",
        "<ul>"
        + "".join(f"<li>{e(s)}</li>" for s in [*env.assumptions, *env.limitations])
        + "</ul>",
    )
    section(
        "Parameters", f"<pre>{e(json.dumps(env.parameters, indent=2, ensure_ascii=False))}</pre>"
    )
    style = (
        "body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1b1f24}"
        "table{border-collapse:collapse;margin:.5rem 0;font-size:13px}td,th{border:1px solid #d0d7de;padding:4px 8px;text-align:left;vertical-align:top}"
        "th{background:#f3f5f7}.note{color:#57606a;font-size:12px}pre{background:#f6f8fa;padding:8px;overflow:auto}"
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width, initial-scale=1'><title>{e(title)}</title><style>{style}</style></head>"
        f"<body><h1>{e(title)}</h1><p class='note'>Generated by Axiom Data Studio from the stored result; values are not recomputed.</p>{''.join(parts)}</body></html>"
    )


__all__ = ["result_html", "summary_csv", "table_csv"]
