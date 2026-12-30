"""Approved schema catalog — the security boundary for plan validation.

Human-approved (or eng-approved) allowlist of tables, columns, types, and join keys.
Do not treat LLM-generated "schema understanding" as the sole authority for this.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from secure_query.kernel.metrics import MetricSpec, metric_definition, metric_tables

ColumnDtype = Literal["int", "float", "str", "datetime", "bool", "json"]
PiiRisk = Literal["none", "low", "high"]


class ColumnSpec(BaseModel):
    """One allowed column in the catalog."""

    name: str
    dtype: ColumnDtype
    description: str = ""
    pii_risk: PiiRisk = "none"
    is_numeric: bool | None = None  # derived from dtype if omitted
    label_for: str | None = Field(
        default=None,
        description="If this FK column, preferred display column as 'Table.Column' for grouping",
    )
    unit: str | None = Field(
        default=None,
        description="Catalog-owned display unit (e.g. USD). Never inferred by the LLM.",
    )

    values: tuple[str, ...] = Field(
        default=(),
        description="Stored values the owner approves showing to the model: the codes of a "
        "category column. Without them the model guesses spellings. Never on a PII column.",
    )

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _no_values_on_pii(self) -> ColumnSpec:
        if self.values and self.pii_risk != "none":
            raise ValueError(f"column {self.name}: `values` is not allowed on a PII column")
        return self

    def numeric(self) -> bool:
        if self.is_numeric is not None:
            return self.is_numeric
        return self.dtype in ("int", "float")


class Snapshot(BaseModel):
    """A table that holds levels: units on hand or an account balance, one row a day for each
    product of a store, or for each account. Adding a level up across days counts it again
    every day, so the kernel refuses that (kernel/rules.py)."""

    date: str = Field(description="The day column")
    per: list[str] = Field(min_length=1, description="What has one row a day")
    levels: list[str] = Field(min_length=1, description="The columns that hold a level")

    model_config = ConfigDict(extra="forbid", frozen=True)


class TableSpec(BaseModel):
    """One allowed table."""

    name: str
    description: str = ""
    columns: list[ColumnSpec]
    display_column: str | None = Field(
        default=None,
        description="Preferred human-readable column for this table (e.g. Genre.Name)",
    )
    snapshot: Snapshot | None = None
    key: list[str] = Field(
        default_factory=list,
        description="The columns that together name one row (an airport and a year), when no single "
        "column does. The kernel trusts it when it works out which joins repeat rows",
    )
    period: str | None = Field(
        default=None,
        description="The column that says which period a row is about (the activity year of a "
        "forecast). A question is about some periods, so a query that reads the table has to say which",
    )

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _key_and_period_exist(self) -> TableSpec:
        missing = [n for n in [*self.key, *([self.period] if self.period else [])] if n not in self.column_map()]
        if missing:
            raise ValueError(f"table {self.name}: key or period names columns it does not have: {missing}")
        return self

    @model_validator(mode="after")
    def _snapshot_columns_exist(self) -> TableSpec:
        if self.snapshot is not None:
            named = [self.snapshot.date, *self.snapshot.per, *self.snapshot.levels]
            missing = [name for name in named if name not in self.column_map()]
            if missing:
                raise ValueError(f"table {self.name}: snapshot names columns it does not have: {missing}")
        return self

    def column_map(self) -> dict[str, ColumnSpec]:
        return {c.name: c for c in self.columns}


class JoinKey(BaseModel):
    """Approved equi-join between two columns.

    Direction matters: `left` is the many side (the foreign key) and `right` is
    the one side (the key it references), as in an information_schema foreign
    key. The kernel uses it to reject joins that would duplicate rows under an
    aggregate.
    """

    left_table: str
    left_column: str
    right_table: str
    right_column: str

    model_config = ConfigDict(extra="forbid", frozen=True)

    def matches(self, lt: str, lc: str, rt: str, rc: str) -> bool:
        forward = (
            self.left_table == lt
            and self.left_column == lc
            and self.right_table == rt
            and self.right_column == rc
        )
        reverse = (
            self.left_table == rt
            and self.left_column == rc
            and self.right_table == lt
            and self.right_column == lc
        )
        return forward or reverse


class Synonym(BaseModel):
    """Maps a natural-language term to a catalog table or column."""

    term: str
    table_id: str
    column_id: str | None = None
    description: str = ""

    model_config = ConfigDict(extra="forbid", frozen=True)


class CertifiedQuery(BaseModel):
    """An analyst-approved answer: one question and the SQL that answers it.

    The planner may route a question that asks exactly the same thing to it instead of
    writing SQL. The SQL still goes through the kernel (allowlist, PII, row filters, limit)
    and the two-readings gate, like any model-written query.
    """

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    question: str = Field(min_length=1)
    sql: str = Field(min_length=1)

    model_config = ConfigDict(extra="forbid", frozen=True)


class CatalogApproval(BaseModel):
    """Who signed off this catalog, and which version it is. Written by a person, not a tool."""

    version: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    approved_at: str = Field(min_length=8, description="ISO date or timestamp of the approval")

    model_config = ConfigDict(extra="forbid", frozen=True)


class Catalog(BaseModel):
    """Tenant-scoped allowlist used by validate()."""

    tenant_id: str
    tables: list[TableSpec]
    join_keys: list[JoinKey] = Field(default_factory=list)
    allow_any_join: bool = Field(
        default=False,
        description=(
            "Dev only: accept any equi-join between catalog columns. When False, "
            "join_keys is a strict allowlist, and an empty list allows no joins."
        ),
    )
    synonyms: list[Synonym] = Field(default_factory=list)
    metrics: list[MetricSpec] = Field(
        default_factory=list,
        description="Analyst-owned metric definitions; ids are listed in planner_summary",
    )
    certified: list[CertifiedQuery] = Field(
        default_factory=list,
        description="Analyst-approved question/SQL pairs the planner may route a question to",
    )
    instructions: list[str] = Field(
        default_factory=list,
        description="Analyst-owned house rules injected into the planner prompt (never SQL)",
    )
    data_ends: date | None = Field(
        default=None,
        description="The last day the data covers. A query that reads the clock is then refused: "
        "'last month' counts back from this day",
    )
    max_limit: int = 10000
    require_limit: bool = True
    approval: CatalogApproval | None = Field(
        default=None,
        description="Sign-off record. A drafted catalog has none; production refuses to start without it.",
    )
    sql_dialect: str = Field(
        default="duckdb",
        description="sqlglot dialect for compile (duckdb locally, postgres, or databricks)",
    )

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def reject_bare_metric_ids(cls, data: Any) -> Any:
        """`metric_ids` named entries in a Python registry; definitions now live here."""
        if isinstance(data, dict) and "metric_ids" in data:
            data = dict(data)
            if data.pop("metric_ids"):
                raise ValueError(
                    "metric_ids is no longer supported: put full metric definitions "
                    "under `metrics` in the catalog"
                )
        return data

    @model_validator(mode="after")
    def validate_certified(self) -> Catalog:
        ids = [c.id for c in self.certified]
        if len(ids) != len(set(ids)):
            raise ValueError("certified answer ids must be unique")
        return self

    @model_validator(mode="after")
    def validate_metrics(self) -> Catalog:
        """Every metric must be unique and expressible over this catalog."""
        # Here and not above: the validator reads the catalog, so this one import closes a circle.
        from secure_query.kernel.sql_validate import metric_errors

        seen: set[str] = set()
        known = set(self.table_map())
        for metric in self.metrics:
            if metric.id in seen:
                raise ValueError(f"duplicate metric id {metric.id!r}")
            seen.add(metric.id)
            missing = sorted(metric_tables(metric) - known)
            if missing:
                raise ValueError(f"metric {metric.id!r} reads tables not in catalog: {missing}")
            if errors := metric_errors(metric, self):
                detail = "; ".join(f"{e.code}: {e.message}" for e in errors)
                raise ValueError(f"metric {metric.id!r} does not validate: {detail}")
        return self

    @classmethod
    def from_json_file(cls, path: str | Path) -> Catalog:
        """Load an approved catalog JSON file (e.g. a reviewed Unity Catalog draft)."""
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    @property
    def metric_ids(self) -> list[str]:
        return [m.id for m in self.metrics]

    def table_map(self) -> dict[str, TableSpec]:
        return {t.name: t for t in self.tables}

    def get_column(self, table_id: str, column_id: str) -> ColumnSpec | None:
        table = self.table_map().get(table_id)
        if table is None:
            return None
        return table.column_map().get(column_id)

    def join_allowed(self, lt: str, lc: str, rt: str, rc: str) -> bool:
        if self.allow_any_join:
            return True
        return any(jk.matches(lt, lc, rt, rc) for jk in self.join_keys)

    def planner_summary(self) -> str:
        """Compact text to send the LLM planner (not raw rows)."""
        lines: list[str] = [f"tenant={self.tenant_id}", "tables:"]
        for table in self.tables:
            label = f"  - {table.name}"
            if table.description:
                label = f"{label}: {table.description}"
            if table.display_column:
                label = f"{label} (prefer group-by label: {table.display_column})"
            lines.append(label)
            for col in table.columns:
                pii = f" [pii={col.pii_risk}]" if col.pii_risk != "none" else ""
                desc = f" — {col.description}" if col.description else ""
                hint = f" → label via {col.label_for}" if col.label_for else ""
                unit = f" [{col.unit}]" if col.unit else ""
                stored = f" values: {', '.join(repr(v) for v in col.values)}" if col.values else ""
                lines.append(f"      {col.name}: {col.dtype}{pii}{unit}{desc}{hint}{stored}")
        if self.synonyms:
            lines.append("synonyms (use these mappings):")
            for syn in self.synonyms:
                target = syn.table_id if syn.column_id is None else f"{syn.table_id}.{syn.column_id}"
                note = f" — {syn.description}" if syn.description else ""
                lines.append(f"  - {syn.term!r} → {target}{note}")
        snapshots = [(t, t.snapshot) for t in self.tables if t.snapshot]
        if snapshots:
            lines.append(
                "levels (a stock on a day; never add one up across days. A total takes one day: get the period's "
                "last day in a subquery that groups by the period, join it on the day and GROUP BY the subquery's "
                "columns; or GROUP BY the day):"
            )
            for table, held in snapshots:
                lines.append(
                    f"  - {table.name}.{', '.join(held.levels)}: one row per {', '.join(held.per)} for each {held.date}"
                )
        keyed = [t for t in self.tables if t.key]
        if keyed:
            lines.append("rows (what has one row; join on all of it, or filter the rest to one value):")
            lines += [f"  - {t.name}: one row for each {' and '.join(t.key)}" for t in keyed]
        periods = [t for t in self.tables if t.period]
        if periods:
            lines.append(
                "periods (these tables hold many periods, past and future. Every SELECT that reads one says which it "
                "means, by a filter on the column or by grouping by it, for each such table it joins; never leave it out):"
            )
            lines += [f"  - {t.name}: {t.period}" for t in periods]
        if self.data_ends:
            lines.append(
                f"the data ends on {self.data_ends}: 'last month', 'this year', 'the latest' count back from "
                f"DATE '{self.data_ends}'. Never read the clock (CURRENT_DATE, NOW())."
            )
        formulas = [m for m in self.metrics if m.kind == "formula"]
        if formulas:
            lines.append(
                "metrics (the owner's formulas. Write METRIC(id) where the value goes, in a SELECT that has the "
                "metric's table in its FROM; the formula is put there for you. METRIC(id) FILTER (WHERE ...) is its "
                "value over some of the rows. A question that uses one of its names is answered with it):"
            )
            for metric in formulas:
                names = f", also called {', '.join(metric.terms)}" if metric.terms else ""
                lines.append(
                    f"  - METRIC({metric.id}) over {metric.source}: {metric.description}{names} = {metric.formula}"
                )
        definitions = [m for m in self.metrics if m.kind != "formula"]
        if definitions:
            lines.append("approved_metrics (owner definitions; a question that asks for one is computed this way):")
            for metric in definitions:
                lines.append(f"  - {metric.id}: {metric.description} = {metric_definition(metric)}")
        if self.certified:
            lines.append(
                'certified_answers (analyst-approved; when the question asks exactly what one asks, '
                'reply {"certified": "<id>"} instead of SQL; otherwise their SQL shows how the owner '
                "queries these tables):"
            )
            for cq in self.certified:
                lines.append(f"  - {cq.id}: {cq.question}")
                lines.append(f"    sql: {' '.join(cq.sql.split())}")
        if self.instructions:
            lines.append("instructions (follow these; they are not SQL):")
            for rule in self.instructions:
                lines.append(f"  - {rule}")
        if self.join_keys:
            lines.append("relationships (many rows on the left per row on the right; join either way, chain through tables):")
            for jk in self.join_keys:
                lines.append(
                    f"  - {jk.left_table}.{jk.left_column} → "
                    f"{jk.right_table}.{jk.right_column}"
                )
        return "\n".join(lines)


def production_problems(catalog: Catalog) -> list[str]:
    """Why this catalog must not serve production traffic; empty when it may."""
    problems = []
    if catalog.approval is None:
        problems.append(
            "the catalog has no `approval` record (version, approved_by, approved_at); "
            "a drafted catalog is not an approved one"
        )
    if catalog.allow_any_join:
        problems.append("`allow_any_join` is a development setting; list the approved join_keys")
    return problems
