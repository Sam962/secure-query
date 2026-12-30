"""LIMIT and ORDER BY: the kernel's row cap, ties at the cut, and what a cut list holds in all."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.errors import ValidationError, sql_error
from secure_query.kernel.query import CompiledQuery


def limit_errors(tree: exp.Expression) -> list[ValidationError]:
    errors: list[ValidationError] = []
    for limit in tree.find_all(exp.Limit, exp.Fetch):
        # LIMIT 100 PERCENT / LIMIT (SELECT …) bypass the integer row cap.
        node = limit.expression if isinstance(limit, exp.Limit) else limit
        options = limit.args.get("limit_options")
        percent = bool(getattr(options, "args", {}).get("percent")) if options is not None else False
        if percent or not (isinstance(node, exp.Literal) and node.is_int):
            errors.append(
                sql_error(
                    "sql.limit",
                    "LIMIT must be a fixed integer (PERCENT / WITH TIES / expressions are not allowed)",
                )
            )
            break
    return errors


def limit_value(query: exp.Expression) -> int | None:
    limit = query.args.get("limit")
    if limit is None:
        return None
    node = limit.expression if isinstance(limit, exp.Limit) else limit
    if isinstance(node, exp.Literal) and node.is_int:
        return int(node.this)
    return None


# Outer-query clauses under which LIMIT n of the source equals LIMIT n of the result.
_PROJECTION_ONLY = frozenset({"expressions", "from", "from_", "limit", "with", "with_"})


def _projected_source(query: exp.Query) -> exp.Select | None:
    """The SELECT a bare-projection query reads, if it reads one CTE or subquery.

    Only then can the outer LIMIT be pushed in: any ORDER BY, OFFSET, WHERE, join,
    GROUP BY, DISTINCT, window or expression needs rows beyond the first n.
    """
    if not isinstance(query, exp.Select):
        return None
    if any(v for k, v in query.args.items() if k not in _PROJECTION_ONLY):
        return None
    for col in query.expressions:
        inner = col.this if isinstance(col, exp.Alias) else col
        if not isinstance(inner, (exp.Column, exp.Star)):
            return None
    from_ = query.args.get("from_") or query.args.get("from")
    src = from_.this if from_ is not None else None
    if isinstance(src, exp.Subquery):
        target = src.this
    elif isinstance(src, exp.Table) and not src.db:
        ctes = {c.alias_or_name.lower(): c.this for c in query.ctes}
        target = ctes.get(src.name.lower())
    else:
        return None
    return target if isinstance(target, exp.Select) else None


def break_ties(tree: exp.Query) -> None:
    """Order by every output column last, so LIMIT keeps the same tied rows on every run."""
    order = tree.args.get("order")
    if not isinstance(tree, exp.Select) or order is None:
        return
    order.set(
        "expressions",
        [
            *order.expressions,
            *(exp.Ordered(this=exp.Literal.number(i)) for i in range(1, len(tree.expressions) + 1)),
        ],
    )
    tree.set("order", order)


TIE_LOOKAHEAD = 100
"""Rows past a LIMIT the tie check reads: it counts tied rows exactly up to this many."""


def sort_keys(tree: exp.Expression) -> list[exp.Expression] | None:
    """A query's ORDER BY expressions, written so they can be selected beside its own columns.
    [] when it has none: then every row ties. None when selecting them would change the result
    (DISTINCT, a star, a set operation)."""
    order = tree.args.get("order")
    if not order:
        return []
    if not isinstance(tree, exp.Select) or tree.args.get("distinct") or any(s.is_star for s in tree.expressions):
        return None
    selects = tree.expressions
    found = []
    for term in order.expressions:
        key = term.this
        if isinstance(key, exp.Literal) and key.is_int:  # ORDER BY 2
            position = int(key.this) - 1
            if not 0 <= position < len(selects):
                return None
            key = selects[position]
        elif isinstance(key, exp.Column) and not key.table:  # ORDER BY an output name
            name = key.name.lower()
            key = next((s for s in selects if isinstance(s, exp.Alias) and s.alias.lower() == name), key)
        found.append((key.this if isinstance(key, exp.Alias) else key).copy())
    return found


def tied_past_limit(
    compiled: CompiledQuery,
    dialect: str,
    shown: int,
    run: Callable[[CompiledQuery], Sequence[Sequence[Any]]],
) -> int:
    """Rows past the query's own LIMIT that rank the same as the last row shown (PLAN P25).

    The kernel's tie-breakers decide which tied rows a LIMIT keeps, so an answer is the same on
    every run, but nothing says that other rows tie. When the query asked for ORDER BY ... LIMIT
    n and the answer has n rows, `run` executes the same query with its sort values added as
    columns and TIE_LOOKAHEAD more rows; the count is exact below that bound. Returns 0 without
    running anything when nothing was cut, the query has no sort or LIMIT of its own, the LIMIT
    is one the kernel imposed (the answer is marked truncated), or added columns would change its
    rows (DISTINCT, a set operation). A tie inside a subquery is not seen.
    """
    check = _tie_check(compiled, dialect, shown) if compiled.row_cap is None and shown > 0 else None
    if check is None:
        return 0
    sql, width = check
    rows = run(CompiledQuery.of(sql))
    if len(rows) <= shown:
        return 0
    last = tuple(rows[shown - 1][-width:])
    tied = 0
    for row in rows[shown:]:
        if tuple(row[-width:]) != last:
            break
        tied += 1
    return tied


def showing_sort_values(compiled: CompiledQuery, dialect: str, shown: int) -> tuple[CompiledQuery, int, bool] | None:
    """The query with the first value it is ranked by as a column too, that column's place, and
    whether the highest comes first. None when it has no ORDER BY ... LIMIT `shown` of its own,
    or when one more column could change its rows."""
    if compiled.row_cap is not None:
        return None
    tree = sqlglot.parse_one(compiled.sql, read=dialect)
    order = tree.args.get("order")
    if not isinstance(tree, exp.Select) or order is None or tree.args.get("offset") or limit_value(tree) != shown:
        return None
    down = bool(order.expressions[0].args.get("desc"))
    if not (keys := sort_keys(tree)):
        return None
    selects = [s.unalias() for s in tree.expressions]
    if keys[0] in selects:
        return compiled, selects.index(keys[0]), down
    tree.set("expressions", [*tree.expressions, exp.alias_(keys[0], "ranked_by_", quoted=True)])
    sql = tree.sql(dialect=dialect, comments=False)
    made = CompiledQuery.of(sql)
    return made, len(selects), down


def _tie_check(compiled: CompiledQuery, dialect: str, shown: int) -> tuple[str, int] | None:
    """The tie check's SQL and how many sort values it adds, or None when there is nothing to check."""
    try:
        tree = sqlglot.parse_one(compiled.sql, read=dialect)
        order = tree.args.get("order")
        if not isinstance(tree, exp.Select) or order is None or tree.args.get("offset") or limit_value(tree) != shown:
            return None
        terms, width = order.expressions, len(tree.expressions)
        if len(terms) > width and all(  # break_ties ordered by every output column last
            isinstance(t.this, exp.Literal) and t.this.is_int and int(t.this.this) == i and not t.args.get("desc")
            for i, t in enumerate(terms[-width:], start=1)
        ):
            order.set("expressions", terms[:-width])
        keys = sort_keys(tree)
        if not keys:
            return None
        tree.set("expressions", [*tree.expressions, *(exp.alias_(k, f"tie_key_{i}") for i, k in enumerate(keys))])
        tree.set("limit", exp.Limit(expression=exp.Literal.number(shown + TIE_LOOKAHEAD)))
        return tree.sql(dialect=dialect, comments=False), len(keys)
    except SqlglotError:  # SQL sqlglot cannot read back is not checked; the answer stands
        return None


def whole_list(compiled: CompiledQuery, dialect: str) -> CompiledQuery | None:
    """What a list the kernel cut at its row limit holds in all, as one row: its number of rows,
    then for each column how many values, how many different ones, the lowest and the highest.
    None when the kernel set no limit."""
    if compiled.row_cap is None:
        return None
    tree = sqlglot.parse_one(compiled.sql, read=dialect)
    names = tree.named_selects
    tree.set("limit", None)
    tree.set("order", None)
    held: list[exp.Expression] = [exp.Count(this=exp.Star())]
    for name in names:
        of = exp.column(name, quoted=True)
        held += [exp.Count(this=of), exp.Count(this=exp.Distinct(expressions=[of.copy()])),
                 exp.Min(this=of.copy()), exp.Max(this=of.copy())]
    sql = exp.select(*held).from_(tree.subquery("whole")).sql(dialect=dialect)
    return CompiledQuery.of(sql)


def enforce_limit(tree: exp.Query, catalog: Catalog) -> int | None:
    """Cap the outer LIMIT, and push it into the CTE/subquery a bare projection reads.

    `WITH i AS (SELECT * FROM Invoice) SELECT * FROM i LIMIT 10` would otherwise
    materialize every Invoice row on a warehouse that does not inline the CTE.
    Returns the cap when the kernel imposed it (the query asked for no limit or a larger one).
    """
    value = limit_value(tree)
    if value is None and not catalog.require_limit:
        return None
    cap = min(value or catalog.max_limit, catalog.max_limit)
    imposed = value is None or value > catalog.max_limit
    if imposed:
        tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    source = _projected_source(tree)
    if source is not None:
        inner = limit_value(source)
        if inner is None or inner > cap:
            source.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    return cap if imposed else None
