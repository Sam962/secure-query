"""Deterministic LogicalPlan -> DuckDB SQL compiler via sqlglot AST construction.

No string interpolation. Identifiers and literals are sqlglot nodes only.
Change dialect= below if your target is not DuckDB.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from sqlglot import exp

from secure_query.kernel.catalog import JoinKey
from secure_query.kernel.logical_plan import (
    Aggregation,
    Between,
    ColumnRef,
    Eq,
    Filter,
    GroupBy,
    Gt,
    Gte,
    In,
    IsNull,
    Join,
    Like,
    LiteralValue,
    LogicalPlan,
    Lt,
    Lte,
    NotEq,
    NotIn,
    NotNull,
    OrderBy,
    TimeBucket,
)

# Default compile target. Override in compile() call sites if you fork for Postgres/etc.
DEFAULT_DIALECT = "duckdb"
_COMPILE_CACHE: OrderedDict[tuple[str, ...], CompiledQuery] = OrderedDict()
_COMPILE_CACHE_MAX = 256
# compile() runs on FastAPI's thread pool; OrderedDict reordering is not thread-safe.
_COMPILE_CACHE_LOCK = threading.Lock()


class CompilationError(Exception):
    """Raised when the compiler encounters an LQP node it cannot handle."""

    def __init__(self, message: str, node_path: str = "$") -> None:
        self.node_path = node_path
        super().__init__(f"[{node_path}] {message}")


@dataclass(frozen=True)
class SemiJoin:
    """Filters on many-side tables of a list plan, compiled as one EXISTS.

    Joining a one-to-many table to filter a list repeats the source rows; the
    EXISTS keeps the list at source grain. `steps` start at plan.source.
    """

    steps: tuple[tuple[str, str, JoinKey], ...]
    filter_indexes: tuple[int, ...]


@dataclass(frozen=True)
class CompiledQuery:
    """Output of the compiler: SQL text plus integrity hashes for audit/replay."""

    sql: str
    plan_hash: str
    sql_hash: str
    parameters: list[object]
    row_cap: int | None = None
    """The LIMIT the kernel imposed because the query asked for none or a larger one. An
    answer that reaches it may be cut, and the engine marks it truncated."""


def compile(
    plan: LogicalPlan,
    *,
    dialect: str = DEFAULT_DIALECT,
    projection: list[ColumnRef] | None = None,
    semi_joins: Sequence[SemiJoin] = (),
) -> CompiledQuery:
    """Compile a LogicalPlan to dialect SQL via sqlglot AST.

    Returns a CompiledQuery with the SQL text and integrity hashes.
    Raises CompilationError on unhandled nodes or invalid structure.

    `projection` names the columns a list intent may return. Without it the
    compiler falls back to `SELECT *`, which cannot honour column-level policy —
    so production callers should use validate_and_compile, which supplies it.
    """
    plan_hash = _hash_plan(plan)
    proj_key = ",".join(f"{c.table_id}.{c.column_id}" for c in (projection or []))
    semi_key = repr([(sj.steps, sj.filter_indexes) for sj in semi_joins])
    cache_key = (plan_hash, dialect, proj_key, semi_key)
    with _COMPILE_CACHE_LOCK:
        cached = _COMPILE_CACHE.get(cache_key)
        if cached is not None:
            _COMPILE_CACHE.move_to_end(cache_key)
            return cached

    select = _build_select(plan, projection, semi_joins)
    sql = select.sql(dialect=dialect, pretty=False)
    sql_hash = hashlib.sha256(sql.encode()).hexdigest()
    compiled = CompiledQuery(
        sql=sql,
        plan_hash=plan_hash,
        sql_hash=sql_hash,
        parameters=[],
    )
    with _COMPILE_CACHE_LOCK:
        _COMPILE_CACHE[cache_key] = compiled
        while len(_COMPILE_CACHE) > _COMPILE_CACHE_MAX:
            _COMPILE_CACHE.popitem(last=False)
    return compiled


def compile_ratio(
    plan: LogicalPlan,
    *,
    numerator_alias: str,
    denominator_alias: str,
    alias: str,
    dialect: str = DEFAULT_DIALECT,
) -> CompiledQuery:
    """Compile an already-validated plan, replacing two aggregates with their ratio.

    FROM / JOIN / WHERE / GROUP BY come from the plan unchanged, so injected row
    filters apply. The numerator is cast to DOUBLE (no integer division) and a
    zero denominator yields NULL rather than an error.
    """
    select = _build_select(plan)
    measures: dict[str, exp.Expression] = {}
    keep: list[exp.Expression] = []
    for proj in select.expressions:
        if isinstance(proj, exp.Alias) and proj.alias in (numerator_alias, denominator_alias):
            measures[proj.alias] = proj.this
        else:
            keep.append(proj)
    if set(measures) != {numerator_alias, denominator_alias}:
        raise CompilationError("ratio plan must select numerator and denominator", "$.aggregations")

    ratio = exp.Div(
        this=exp.Cast(this=measures[numerator_alias], to=exp.DataType.build("double")),
        expression=exp.Nullif(
            this=measures[denominator_alias], expression=exp.Literal.number(0)
        ),
    )
    ratio_alias = exp.to_identifier(alias, quoted=True)
    select.set("expressions", [*keep, exp.Alias(this=ratio, alias=ratio_alias)])
    if plan.group_by and not plan.order_by:
        select = select.order_by(
            exp.Ordered(this=exp.Column(this=ratio_alias.copy()), desc=True)
        )

    sql = select.sql(dialect=dialect, pretty=False)
    return CompiledQuery(
        sql=sql,
        plan_hash=_hash_plan(plan),
        sql_hash=hashlib.sha256(sql.encode()).hexdigest(),
        parameters=[],
    )


def _build_select(
    plan: LogicalPlan,
    projection: list[ColumnRef] | None = None,
    semi_joins: Sequence[SemiJoin] = (),
) -> exp.Select:
    """Build the full SELECT expression from a LogicalPlan."""
    select = exp.Select()

    select = select.from_(exp.Table(this=exp.to_identifier(plan.source, quoted=True)))

    semi_tables = {to for sj in semi_joins for _, to, _ in sj.steps}
    for join in plan.joins:
        if join.right_table not in semi_tables:
            select = _apply_join(select, join)

    moved = {i for sj in semi_joins for i in sj.filter_indexes}
    for i, filt in enumerate(plan.filters):
        if i not in moved:
            select = select.where(compile_filter(filt))
    for sj in semi_joins:
        filters = [plan.filters[i] for i in sj.filter_indexes]
        select = select.where(exists_through(sj.steps, filters, plan.source))

    if plan.group_by:
        select = _apply_group_by(select, plan.group_by, plan.aggregations)
    elif plan.aggregations:
        for agg in plan.aggregations:
            select = select.select(_compile_aggregation(agg))
    elif projection:
        for col in projection:
            select = select.select(_compile_column_ref(col))
    else:
        select = select.select("*")

    aggs = {agg.alias: agg for agg in plan.aggregations}
    for having in plan.having:
        if having.alias not in aggs:
            raise CompilationError(f"HAVING alias {having.alias!r} is not an aggregation", "$.having")
        select = select.having(
            _COMPARISON_EXPRS[having.op](
                this=_aggregate_expr(aggs[having.alias]), expression=_compile_literal(having.value)
            )
        )

    buckets = {tb.column: tb for tb in (plan.group_by.time_buckets if plan.group_by else [])}
    for ob in plan.order_by:
        select = _apply_order_by(select, ob, buckets)

    if plan.limit is not None:
        select = select.limit(plan.limit)

    return select


def _apply_join(select: exp.Select, join: Join) -> exp.Select:
    """Add a JOIN clause to the SELECT."""
    if join.kind == "cross" or not join.conditions:
        raise CompilationError(
            "Cross joins are not allowed; join conditions are required",
            "$.joins",
        )
    right_table = exp.Table(this=exp.to_identifier(join.right_table, quoted=True))

    on_clause: exp.Expression | None = None
    for cond in join.conditions:
        eq = exp.EQ(
            this=_compile_column_ref(cond.left),
            expression=_compile_column_ref(cond.right),
        )
        if on_clause is None:
            on_clause = eq
        else:
            on_clause = exp.And(this=on_clause, expression=eq)

    return select.join(right_table, on=on_clause, join_type=join.kind.upper())


def _apply_group_by(
    select: exp.Select,
    group_by: GroupBy,
    aggregations: list[Aggregation],
) -> exp.Select:
    """Apply GROUP BY columns/time_buckets and select group keys + aggregates."""
    group_exprs: list[exp.Expression] = []

    for col in group_by.columns:
        col_expr = _compile_column_ref(col)
        select = select.select(col_expr.copy())
        group_exprs.append(col_expr)

    for tb in group_by.time_buckets:
        tb_expr = _compile_time_bucket(tb)
        select = select.select(
            exp.Alias(
                this=tb_expr,
                alias=exp.to_identifier(f"{tb.column.column_id}_{tb.grain}", quoted=True),
            )
        )
        group_exprs.append(tb_expr.copy())

    for agg in aggregations:
        select = select.select(_compile_aggregation(agg))

    for ge in group_exprs:
        select = select.group_by(ge.copy(), append=True)

    return select


def _apply_order_by(
    select: exp.Select, ob: OrderBy, buckets: dict[ColumnRef, TimeBucket] | None = None
) -> exp.Select:
    """Add an ORDER BY clause. A time-bucketed column sorts by its bucket expression."""
    desc = ob.direction == "desc"

    if ob.column is not None and buckets and ob.column in buckets:
        order_expr = _compile_time_bucket(buckets[ob.column])
    elif ob.column is not None:
        order_expr = _compile_column_ref(ob.column)
    elif ob.alias is not None:
        order_expr = exp.Column(this=exp.to_identifier(ob.alias, quoted=True))
    else:
        raise CompilationError("OrderBy has neither column nor alias", "$.order_by")

    ordered = exp.Ordered(this=order_expr, desc=desc)
    return select.order_by(ordered, append=True)


def _compile_column_ref(col: ColumnRef) -> exp.Column:
    """Compile a ColumnRef to a qualified sqlglot Column."""
    return exp.Column(
        this=exp.to_identifier(col.column_id, quoted=True),
        table=exp.to_identifier(col.table_id, quoted=True),
    )


def _compile_literal(lit: LiteralValue) -> exp.Expression:
    """Compile a LiteralValue to a typed sqlglot Literal."""
    if lit.type == "string":
        return exp.Literal.string(str(lit.value))
    if lit.type == "integer":
        return exp.Literal.number(int(lit.value))
    if lit.type == "float":
        return exp.Literal.number(float(lit.value))
    if lit.type == "boolean":
        return exp.Boolean(this=bool(lit.value))
    if lit.type == "date":
        val = lit.value
        if isinstance(val, date):
            return exp.Cast(
                this=exp.Literal.string(val.isoformat()),
                to=exp.DataType(this=exp.DataType.Type.DATE),
            )
        return exp.Literal.string(str(val))
    if lit.type == "datetime":
        val = lit.value
        if isinstance(val, datetime):
            return exp.Cast(
                this=exp.Literal.string(val.isoformat()),
                to=exp.DataType(this=exp.DataType.Type.TIMESTAMP),
            )
        return exp.Literal.string(str(val))
    raise CompilationError(f"Unknown literal type: {lit.type}", "$.literal")


def _compile_value(val: ColumnRef | LiteralValue) -> exp.Expression:
    """Compile a filter value that can be either a ColumnRef or LiteralValue."""
    if isinstance(val, ColumnRef):
        return _compile_column_ref(val)
    return _compile_literal(val)


def compile_filter(filt: Filter) -> exp.Expression:
    """Compile a Filter predicate to a sqlglot expression."""
    left = _compile_column_ref(filt.column)

    if isinstance(filt, Eq):
        return exp.EQ(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, NotEq):
        return exp.NEQ(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Lt):
        return exp.LT(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Lte):
        return exp.LTE(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Gt):
        return exp.GT(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, Gte):
        return exp.GTE(this=left, expression=_compile_value(filt.value))
    if isinstance(filt, In):
        values = [_compile_literal(v) for v in filt.values]
        return exp.In(this=left, expressions=values)
    if isinstance(filt, NotIn):
        values = [_compile_literal(v) for v in filt.values]
        return exp.Not(this=exp.In(this=left, expressions=values))
    if isinstance(filt, Between):
        return exp.Between(
            this=left,
            low=_compile_literal(filt.low),
            high=_compile_literal(filt.high),
        )
    if isinstance(filt, IsNull):
        return exp.Is(this=left, expression=exp.Null())
    if isinstance(filt, NotNull):
        return exp.Not(this=exp.Is(this=left, expression=exp.Null()))
    if isinstance(filt, Like):
        return exp.Like(this=left, expression=_compile_literal(filt.pattern))
    raise CompilationError(f"Unknown filter op: {getattr(filt, 'op', '?')}", "$.filters")


_COMPARISON_EXPRS: dict[str, type[exp.Binary]] = {
    "eq": exp.EQ,
    "ne": exp.NEQ,
    "lt": exp.LT,
    "lte": exp.LTE,
    "gt": exp.GT,
    "gte": exp.GTE,
}


def _compile_aggregation(agg: Aggregation) -> exp.Expression:
    """Compile an Aggregation to an aliased sqlglot aggregate."""
    return exp.Alias(this=_aggregate_expr(agg), alias=exp.to_identifier(agg.alias, quoted=True))


def _aggregate_expr(agg: Aggregation) -> exp.Expression:
    """The aggregate call without its alias (HAVING repeats it; not every dialect
    lets HAVING reference a SELECT alias)."""
    fn_map = {
        "count": "COUNT",
        "count_distinct": "COUNT",
        "sum": "SUM",
        "avg": "AVG",
        "min": "MIN",
        "max": "MAX",
    }

    fn_name = fn_map.get(agg.fn)
    if fn_name is None:
        raise CompilationError(f"Unknown aggregate function: {agg.fn}", "$.aggregations")

    if agg.fn == "count" and agg.column is None:
        inner: exp.Expression = exp.Star()
    elif agg.column is not None:
        inner = _compile_column_ref(agg.column)
    else:
        raise CompilationError(
            f"Aggregate '{agg.fn}' requires a column (only count allows None)",
            "$.aggregations",
        )

    if agg.fn == "count_distinct":
        agg_expr: exp.Expression = exp.Count(this=exp.Distinct(expressions=[inner]))
    else:
        agg_expr = exp.Anonymous(this=fn_name, expressions=[inner])
    return agg_expr


def _compile_time_bucket(tb: TimeBucket) -> exp.Expression:
    """Compile a TimeBucket to a DATE_TRUNC expression."""
    col_expr = _compile_column_ref(tb.column)
    grain_literal = exp.Literal.string(tb.grain)
    return exp.Anonymous(this="DATE_TRUNC", expressions=[grain_literal, col_expr])


def _hash_plan(plan: LogicalPlan) -> str:
    """Compute a stable SHA-256 hash of the plan's canonical JSON form."""
    return hashlib.sha256(plan.to_json().encode()).hexdigest()


def exists_through(path: Sequence, filters: Sequence[Filter], outer: str) -> exp.Expression:
    """EXISTS (SELECT 1 FROM t1 JOIN t2 ... WHERE t1.k = outer.k AND <filters>).

    `path` is (from_table, to_table, JoinKey) steps starting at `outer`'s table;
    a semi-join never repeats the outer rows, whichever way the keys point.
    """

    def ident(name: str) -> exp.Identifier:
        return exp.to_identifier(name, quoted=True)

    first_from, first_to, first_key = path[0]
    from_col, to_col = (
        (first_key.left_column, first_key.right_column)
        if first_key.left_table == first_from
        else (first_key.right_column, first_key.left_column)
    )
    sub = exp.select(exp.Literal.number(1)).from_(exp.Table(this=ident(first_to)))
    sub = sub.where(
        exp.EQ(
            this=exp.Column(this=ident(to_col), table=ident(first_to)),
            expression=exp.Column(this=ident(from_col), table=ident(outer)),
        )
    )
    for prev, node, key in path[1:]:
        left_col, right_col = (
            (key.left_column, key.right_column) if key.left_table == prev else (key.right_column, key.left_column)
        )
        sub = sub.join(
            exp.Table(this=ident(node)),
            on=exp.EQ(
                this=exp.Column(this=ident(left_col), table=ident(prev)),
                expression=exp.Column(this=ident(right_col), table=ident(node)),
            ),
        )
    for filt in filters:
        sub = sub.where(compile_filter(filt))
    return exp.Exists(this=sub)
