"""Template answers without sending result cells to an LLM."""

from __future__ import annotations

import math
from decimal import Decimal
from numbers import Integral, Real
from typing import Any, Sequence

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from secure_query.engine.execute import ExecutionResult
from secure_query.kernel.catalog import Catalog
from secure_query.kernel.limits import TIE_LOOKAHEAD
from secure_query.kernel.query import CompiledQuery

# Binary float dust around invoice money (523.0600000000003).
_CENT_REL_TOL = 1e-8


def format_result_value(value: Any) -> Any:
    """Clean a single cell for API/CLI display. Does not change executed SQL."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Decimal):
        return _clean_float(float(value))
    if isinstance(value, Real):
        return _clean_float(float(value))
    return value


def format_result_cell(value: Any, *, unit: str | None = None) -> str:
    """Plain-text cell: USD as $523.06, other money-like floats as two decimals."""
    cleaned = format_result_value(value)
    if unit == "USD" and isinstance(cleaned, (int, float)) and not isinstance(cleaned, bool):
        return _format_usd(float(cleaned))
    if isinstance(cleaned, float):
        cents = round(cleaned, 2)
        if math.isfinite(cleaned) and abs(cleaned - cents) < 1e-9:
            return f"{cents:.2f}"
        text = f"{cleaned:.10f}".rstrip("0").rstrip(".")
        return text
    return str(cleaned)


def result_column_units(
    columns: Sequence[str], *, catalog: Catalog | None, compiled: CompiledQuery | None
) -> list[str | None]:
    """Catalog unit per result column. None when the column is not a measured amount."""
    units: list[str | None] = [None] * len(columns)
    if catalog is None or compiled is None:
        return units
    try:
        scope = build_scope(sqlglot.parse_one(compiled.sql, read=catalog.sql_dialect))
    except SqlglotError:
        return units
    if scope is None or not isinstance(scope.expression, exp.Select) or len(scope.expression.expressions) != len(columns):
        return units
    return [_unit(output, scope, catalog) for output in scope.expression.expressions]


def _unit(node: exp.Expression, scope: Scope, catalog: Catalog) -> str | None:
    """The unit of the catalog column whose amount this is: the column, or a total, average, lowest
    or highest of it. Anything computed (a ratio, a product, a count) has none that is known."""
    while isinstance(node, (exp.Alias, exp.Paren, exp.Round, exp.Sum, exp.Avg, exp.Min, exp.Max)):
        node = node.this
    if not isinstance(node, exp.Column):
        return None
    source = scope.sources.get(node.table)
    if isinstance(source, exp.Table):
        spec = catalog.get_column(source.name, node.name)
        return spec.unit if spec is not None else None
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return None
    for output in source.expression.expressions:
        if output.alias_or_name.lower() == node.name.lower():
            return _unit(output, source, catalog)
        if isinstance(output, exp.Star) and len(source.sources) == 1:  # a table behind a row filter
            return _unit(exp.column(node.name, table=next(iter(source.sources))), source, catalog)
    return None


def money_scale_note(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    units: Sequence[str | None],
) -> str | None:
    """One line stating USD is unscaled and which magnitude band the values fall in."""
    _ = columns
    peak = 0.0
    has_usd = False
    for row in rows:
        for i, unit in enumerate(units):
            if unit != "USD" or i >= len(row):
                continue
            has_usd = True
            value = row[i]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            peak = max(peak, abs(float(value)))
    if not has_usd:
        return None
    band = _scale_band(peak)
    return (
        "Amounts are US dollars (USD), unscaled — not in thousands or millions. "
        f"The largest value is in the {band} of dollars."
    )


def tie_note(tied: int) -> str | None:
    """The line for rows the query's own LIMIT left out that rank the same as the last row
    shown (PLAN P25)."""
    if tied < 1:
        return None
    if tied >= TIE_LOOKAHEAD:
        return f"Tie at the limit: {TIE_LOOKAHEAD} or more rows rank the same as the last row shown and were left out."
    if tied == 1:
        return "Tie at the limit: 1 more row ranks the same as the last row shown and was left out."
    return f"Tie at the limit: {tied} more rows rank the same as the last row shown and were left out."


def format_template_answer(
    question: str,
    result: ExecutionResult,
    *,
    catalog: Catalog | None = None,
    compiled: CompiledQuery | None = None,
    max_rows_show: int = 10,
    tied_past_limit: int = 0,
) -> str:
    """Deterministic answer: small result table. No LLM."""
    units = result_column_units(
        result.columns, catalog=catalog, compiled=compiled
    )
    lines = [f"Question: {question}"]
    lines.append(f"Rows returned: {len(result.rows)}" + (" (truncated)" if result.truncated else ""))
    tie = tie_note(tied_past_limit)
    if tie:
        lines.append(tie)
    note = money_scale_note(result.columns, result.rows, units)
    if note:
        lines.append(note)
    if not result.rows:
        lines.append("No matching rows.")
        return "\n".join(lines)
    headers = [
        f"{name} ({unit})" if unit else name
        for name, unit in zip(result.columns, units, strict=True)
    ]
    header = " | ".join(headers)
    lines.append(header)
    lines.append("-" * min(len(header), 80))
    for row in result.rows[:max_rows_show]:
        lines.append(
            " | ".join(
                format_result_cell(c, unit=u)
                for c, u in zip(row, units, strict=False)
            )
        )
    if len(result.rows) > max_rows_show:
        lines.append(f"... and {len(result.rows) - max_rows_show} more rows")
    return "\n".join(lines)


def _scale_band(peak: float) -> str:
    if peak >= 1_000_000_000:
        return "billions"
    if peak >= 1_000_000:
        return "millions"
    if peak >= 1_000:
        return "thousands"
    if peak >= 100:
        return "hundreds"
    if peak >= 10:
        return "tens"
    return "ones"


def _format_usd(value: float) -> str:
    cleaned = format_result_value(value)
    number = float(cleaned) if isinstance(cleaned, (int, float)) else value
    if not math.isfinite(number):
        return str(number)
    sign = "-" if number < 0 else ""
    return f"{sign}${abs(number):,.2f}"


def _clean_float(value: float) -> float | int:
    if not math.isfinite(value):
        return value
    cents = round(value, 2)
    if abs(value - cents) < _CENT_REL_TOL * max(1.0, abs(value)):
        if cents == int(cents):
            return int(cents)
        return cents
    cleaned = round(value, 10)
    if cleaned == int(cleaned):
        return int(cleaned)
    return cleaned
