"""Report exports: spreadsheet-safe CSV and a static, script-free HTML summary.

CSV safety: user-controlled *text* cells beginning with ``= + - @`` (or tab / CR) are
prefixed with a single quote so spreadsheet applications do not evaluate them as formulas
(OWASP "CSV injection"). Numeric cells are written as numbers and never altered; the raw,
typed values remain available in the JSON report and the Parquet snapshot.
"""

from __future__ import annotations

import csv
import html
import io
from collections.abc import Iterable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from axiom_engine.contracts.profile import ProfileEnvelope
from axiom_engine.contracts.quality import QualityEnvelope

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _is_number_text(value: str) -> bool:
    try:
        Decimal(value)
    except InvalidOperation:
        return False
    return value.strip() == value


def safe_cell(value: Any, *, numeric_text: bool = False) -> Any:
    """Neutralise formula-like text. ``numeric_text`` allows exact decimal strings through."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return value
    text = str(value)
    if numeric_text and _is_number_text(text):
        return text
    if text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _csv(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


PROFILE_COLUMNS = [
    "column",
    "logical_type",
    "unit",
    "non_null_count",
    "null_count",
    "null_rate",
    "distinct_count",
    "finite_count",
    "nan_count",
    "pos_inf_count",
    "neg_inf_count",
    "min",
    "max",
    "mean",
    "std_sample",
    "variance_sample",
    "p05",
    "p25",
    "p50",
    "p75",
    "p95",
    "top_value",
    "top_value_count",
    "true_count",
    "false_count",
    "temporal_min",
    "temporal_max",
    "warnings",
]


def profile_csv(env: ProfileEnvelope) -> str:
    rows = []
    for c in env.result.columns:
        n = c.numeric
        q = {round(v.p, 2): v.value for v in n.quantiles} if n else {}
        top = c.categorical.top_values[0] if c.categorical and c.categorical.top_values else None
        numeric_ok = n is not None
        rows.append(
            [
                safe_cell(c.name),
                c.logical_type.value,
                safe_cell(c.unit),
                c.non_null_count,
                c.null_count,
                safe_cell(c.null_rate),
                c.distinct_count,
                safe_cell(n.finite_count if n else None),
                safe_cell(n.nan_count if n else None),
                safe_cell(n.pos_inf_count if n else None),
                safe_cell(n.neg_inf_count if n else None),
                safe_cell(n.min if n else None, numeric_text=numeric_ok),
                safe_cell(n.max if n else None, numeric_text=numeric_ok),
                safe_cell(n.mean if n else None),
                safe_cell(n.std if n else None),
                safe_cell(n.variance if n else None),
                *(safe_cell(q.get(p)) for p in (0.05, 0.25, 0.5, 0.75, 0.95)),
                safe_cell(top.value if top else None),
                safe_cell(top.count if top else None),
                safe_cell(c.boolean.true_count if c.boolean else None),
                safe_cell(c.boolean.false_count if c.boolean else None),
                safe_cell(c.temporal.min if c.temporal else None),
                safe_cell(c.temporal.max if c.temporal else None),
                safe_cell(";".join(w.code for w in c.warnings)),
            ]
        )
    return _csv(PROFILE_COLUMNS, rows)


QUALITY_COLUMNS = [
    "rule_id",
    "kind",
    "columns",
    "description",
    "status",
    "n_evaluated",
    "n_excluded",
    "n_failed",
    "failure_rate",
    "max_failure_rate",
    "undefined_reason",
    "note",
]


def quality_csv(env: QualityEnvelope) -> str:
    rows = [
        [
            safe_cell(r.rule_id),
            r.kind,
            safe_cell(";".join(r.columns)),
            safe_cell(r.description),
            r.status.value,
            r.n_evaluated,
            r.n_excluded,
            r.n_failed,
            safe_cell(r.failure_rate),
            r.max_failure_rate,
            safe_cell(r.undefined_reason),
            safe_cell(r.note),
        ]
        for r in env.result.results
    ]
    return _csv(QUALITY_COLUMNS, rows)


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def profile_html(env: ProfileEnvelope, *, dataset_name: str, version_number: int) -> str:
    """Self-contained HTML summary (no scripts, no external resources, all text escaped)."""
    e = html.escape
    p = env.result
    pop = env.population
    mode = (
        "exact (all rows)"
        if pop.exact
        else f"sampled: {pop.n_used:,} of {pop.n_total:,} rows, seed {pop.sample_seed}"
    )
    rows = []
    for c in p.columns:
        n = c.numeric
        rows.append(
            "<tr>"
            + "".join(
                f"<td>{e(_fmt(v))}</td>"
                for v in (
                    c.name,
                    c.logical_type.value + (f" ({c.unit})" if c.unit else ""),
                    c.non_null_count,
                    c.null_count,
                    None if c.null_rate is None else f"{c.null_rate:.2%}",
                    c.distinct_count,
                    n.min if n else None,
                    n.max if n else None,
                    n.mean if n else None,
                    n.std if n else None,
                )
            )
            + "</tr>"
        )
    corr = ""
    if p.correlation:
        corr_rows = "".join(
            f"<tr><td>{e(cp.x)}</td><td>{e(cp.y)}</td><td>{e(_fmt(cp.r))}</td>"
            f"<td>{cp.n_pairs:,}</td><td>{e(cp.undefined_reason or '')}</td></tr>"
            for cp in p.correlation.pairs
        )
        corr = (
            "<h2>Pearson correlation (pairwise-complete finite values)</h2><table><thead><tr>"
            "<th>X</th><th>Y</th><th>r</th><th>paired n</th><th>note</th></tr></thead>"
            f"<tbody>{corr_rows}</tbody></table>"
        )
    limitations = "".join(f"<li>{e(item)}</li>" for item in env.limitations)
    env_rows = "".join(
        f"<li>{e(k)}: {e(v)}</li>" for k, v in sorted(env.provenance.environment.items())
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Profile — {e(dataset_name)} v{version_number}</title>
<style>
body{{font:14px/1.45 system-ui,sans-serif;margin:2rem;color:#0f172a}}
table{{border-collapse:collapse;margin:.5rem 0 1.5rem}}
th,td{{border:1px solid #d5dbe2;padding:4px 8px;text-align:left;font-variant-numeric:tabular-nums}}
th{{background:#eef1f4}} .meta{{color:#3f4a5a}}
</style></head><body>
<h1>Dataset profile — {e(dataset_name)} (v{version_number})</h1>
<p class="meta">Method {e(env.method.id)} v{env.method.version} · {e(env.method.library)}
{e(env.method.library_version)} · {e(mode)}<br>
Input digest {e(env.inputs[0].artifact_digest if env.inputs else "")} ·
run {e(env.provenance.run_id or "")}</p>
<p>Rows: {p.row_count:,} · Profiled rows: {p.profiled_row_count:,} · Columns: {p.column_count}
· Duplicate rows (profiled): {p.duplicate_row_count:,}</p>
<h2>Columns</h2>
<table><thead><tr><th>Column</th><th>Type</th><th>Non-null</th><th>Null</th><th>Null rate</th>
<th>Distinct</th><th>Min</th><th>Max</th><th>Mean</th><th>Std (n-1)</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
{corr}
<h2>Limitations</h2><ul>{limitations}</ul>
<h2>Environment</h2><ul>{env_rows}</ul>
<p class="meta">Generated by Axiom Data Studio from the stored profile artifact. Values are
computed by the engine; this file contains no scripts.</p>
</body></html>
"""
