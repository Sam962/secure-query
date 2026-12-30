"""Approved metrics — named business measures the planner selects instead of inventing aggs.

Metric definitions are catalog data (`Catalog.metrics`), owned by analysts and
loaded from the approved catalog JSON. Nothing here is domain-specific.

Kinds:
    plan     totals of a table, per some columns, over approved joins
    ratio    one such total divided by another
    formula  an SQL expression over one table. The model writes METRIC(id) and the kernel
             puts the formula there (kernel/rules.py), so it is never the model's version

The model reads `plan` and `ratio` as definitions. The catalog loads only when the query each
metric stands for (`metric_query`) passes the checks every query does.
"""

from __future__ import annotations

import re
from typing import Any, Literal

import sqlglot
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlglot import exp

MetricKind = Literal["plan", "ratio", "formula"]

_TOTALS: dict[str, type[exp.AggFunc]] = {
    "count": exp.Count, "count_distinct": exp.Count, "sum": exp.Sum, "avg": exp.Avg, "min": exp.Min, "max": exp.Max,
}  # fmt: skip

_METRIC_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class MetricSpec(BaseModel):
    """One approved metric definition owned by analysts, not the LLM.

    Spec strings are compact so catalog JSON stays readable:
        column       "Table.Column"
        aggregation  "fn:Table.Column:alias" or "count:*:alias"
        measure      "fn:Table.Column" or "count:*"   (ratio numerator/denominator)
        join         "LeftTable:RightTable:Left.Col=Right.Col"
        formula      "SUM(Column) / NULLIF(SUM(Other), 0)" over `source`, in the catalog's dialect
    """

    id: str
    description: str
    kind: MetricKind = "plan"
    source: str | None = None
    group_by: list[str] = Field(default_factory=list)
    aggregations: list[str] = Field(default_factory=list)
    joins: list[str] = Field(default_factory=list)
    numerator: str | None = None
    denominator: str | None = None
    formula: str | None = None
    terms: list[str] = Field(
        default_factory=list,
        description="kind=formula only: names people use for it. A question with one of them is "
        "answered through this metric (or another that lists the same name), or refused",
    )
    default_limit: int = 10
    unit: str | None = Field(
        default=None,
        description="Display unit for the metric result (e.g. USD)",
    )

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def drop_retired_fields(cls, data: Any) -> Any:
        """Catalogs saved while metrics could be written in code carry these two, empty, on every metric."""
        if not isinstance(data, dict):
            return data
        if data.get("kind") == "builtin" or data.get("builder_id"):
            raise ValueError("kind=builtin and builder_id are no longer supported: write the metric as kind=formula")
        if data.get("tables"):
            raise ValueError("a metric's `tables` are read off its definition: remove the field")
        return {k: v for k, v in data.items() if k not in ("builder_id", "tables")}

    @model_validator(mode="after")
    def validate_shape(self) -> MetricSpec:
        """Reject malformed definitions at catalog load, not at query time."""
        if not _METRIC_ID_RE.match(self.id):
            raise ValueError(f"metric id {self.id!r} must be lower_snake_case")
        if not self.source:
            raise ValueError(f"{self.kind} metric {self.id!r} requires source")
        if self.kind == "formula":
            if not self.formula:
                raise ValueError(f"formula metric {self.id!r} requires formula")
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", self.id):
                raise ValueError(f"formula metric {self.id!r}: the model writes METRIC(id), so use a-z, 0-9 and _")
            if self.aggregations or self.numerator or self.denominator or self.joins or self.group_by:
                raise ValueError(f"formula metric {self.id!r} takes only source, formula and terms")
            return self
        if self.formula or self.terms:
            raise ValueError(f"metric {self.id!r}: formula and terms are only valid for kind=formula")
        for ref in self.group_by:
            _parse_col(ref)
        for spec in self.joins:
            _parse_join(spec)
        if self.kind == "plan":
            if not self.aggregations:
                raise ValueError(f"plan metric {self.id!r} requires aggregations")
            if self.numerator or self.denominator:
                raise ValueError(f"plan metric {self.id!r}: numerator/denominator are ratio-only")
            for spec in self.aggregations:
                _parse_agg(spec)
        else:
            if not (self.numerator and self.denominator):
                raise ValueError(f"ratio metric {self.id!r} requires numerator and denominator")
            if self.aggregations:
                raise ValueError(f"ratio metric {self.id!r}: use numerator/denominator, not aggregations")
            _parse_measure(self.numerator)
            _parse_measure(self.denominator)
        return self


def _parse_col(ref: str) -> tuple[str, str]:
    table, sep, column = ref.partition(".")
    if not sep or not table or not column:
        raise ValueError(f"bad column ref: {ref!r} (expected 'Table.Column')")
    return table, column


def _parse_measure(spec: str) -> tuple[str, tuple[str, str] | None]:
    """Parse 'fn:Table.Column' or 'count:*' into the function and its column."""
    parts = spec.split(":")
    if len(parts) != 2:
        raise ValueError(f"bad measure spec: {spec!r} (expected 'fn:Table.Column')")
    fn, col = parts
    if fn not in _TOTALS:
        raise ValueError(f"bad measure spec: {spec!r} (the function is one of {', '.join(_TOTALS)})")
    if col == "*" and fn != "count":
        raise ValueError(f"bad measure spec: {spec!r} (only count takes *)")
    return fn, None if col == "*" else _parse_col(col)


def _parse_agg(spec: str) -> tuple[str, tuple[str, str] | None]:
    """Parse 'fn:Table.Column:alias' or 'count:*:alias'."""
    parts = spec.split(":")
    if len(parts) != 3 or not parts[2]:
        raise ValueError(f"bad aggregation spec: {spec!r}")
    return _parse_measure(":".join(parts[:2]))


def _parse_join(spec: str) -> tuple[str, str, tuple[str, str], tuple[str, str]]:
    parts = spec.split(":", 2)
    if len(parts) != 3 or "=" not in parts[2]:
        raise ValueError(f"bad join spec: {spec!r} (expected 'Left:Right:Left.Col=Right.Col')")
    left, right = parts[2].split("=", 1)
    return parts[0], parts[1], _parse_col(left), _parse_col(right)


def _measures(metric: MetricSpec) -> list[tuple[str, tuple[str, str] | None]]:
    if metric.kind == "ratio":
        return [_parse_measure(m) for m in (metric.numerator, metric.denominator) if m]
    return [_parse_agg(spec) for spec in metric.aggregations]


def metric_query(metric: MetricSpec, dialect: str) -> exp.Select:
    """The metric as the query it stands for, so that it passes the checks every query does."""
    source = exp.table_(str(metric.source), quoted=True)
    if metric.kind == "formula":
        formula = sqlglot.parse_one(str(metric.formula), read=dialect)
        return exp.select(exp.alias_(formula, "value")).from_(source)

    def column(ref: tuple[str, str]) -> exp.Column:
        return exp.column(ref[1], table=ref[0], quoted=True)

    keys = [column(_parse_col(ref)) for ref in metric.group_by]
    totals = []
    for i, (fn, ref) in enumerate(_measures(metric)):
        of: exp.Expression = exp.Star() if ref is None else column(ref)
        if fn == "count_distinct":
            of = exp.Distinct(expressions=[of])
        totals.append(exp.alias_(_TOTALS[fn](this=of), f"measure_{i}"))
    query = exp.select(*keys, *totals).from_(source)
    for _, right, one, other in map(_parse_join, metric.joins):
        query = query.join(exp.table_(right, quoted=True), on=exp.EQ(this=column(one), expression=column(other)))
    return query.group_by(*(key.copy() for key in keys)) if keys else query


def metric_tables(metric: MetricSpec) -> frozenset[str]:
    """Every table a metric reads. Used to filter metrics onto a principal catalog."""
    tables = {metric.source} if metric.source else set()
    for left, right, _, _ in map(_parse_join, metric.joins):
        tables |= {left, right}
    refs = [_parse_col(ref) for ref in metric.group_by] + [ref for _, ref in _measures(metric)]
    return frozenset(tables | {ref[0] for ref in refs if ref is not None})


def metric_definition(metric: MetricSpec) -> str:
    """The owner's definition as the SQL planner reads it: what is computed, from where, per what."""
    if metric.kind == "formula":
        return f"{metric.formula} over {metric.source}"

    def measure(spec: str) -> str:
        fn, _, col = spec.partition(":")
        col = col.split(":")[0]
        if fn == "count_distinct":
            return f"COUNT(DISTINCT {col})"
        return f"{fn.upper()}({col})"

    if metric.kind == "ratio":
        what = f"{measure(metric.numerator or '')} / {measure(metric.denominator or '')}"
    else:
        what = ", ".join(measure(a) for a in metric.aggregations)
    parts = [f"{what} over {metric.source}"]
    if metric.group_by:
        parts.append(f"per {', '.join(metric.group_by)}")
    if metric.joins:
        parts.append("joining " + ", ".join(j.split(":", 2)[2] for j in metric.joins))
    return "; ".join(parts)
