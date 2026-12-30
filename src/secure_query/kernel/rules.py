"""The owner's rules that a query has to keep, declared in the catalog.

  levels    a stock on a day (units on hand, an account balance) is never added up across days
  the end   the owner says which day the data ends; no query reads the clock
  periods   a query says which periods it means of a table that holds many (a forecast's years)
  metrics   METRIC(id) becomes the owner's formula, so the model never writes its own version

A catalog that declares none is checked as before.
"""

from __future__ import annotations

from collections.abc import Iterator

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from secure_query.kernel.catalog import Catalog, TableSpec
from secure_query.kernel.errors import ValidationError, sql_error
from secure_query.kernel.grain import (
    COMPARES,
    ROW,
    Facts,
    Path,
    aggregates,
    collapses,
    outputs,
    query_of,
    read_by,
    window_of,
)

# Levels


def level_errors(facts: Facts) -> list[ValidationError]:
    """SUMs of this SELECT that add a level of one thing on two days.

    A total is right when what the level is kept for (a store's product, an account) and the
    group it is added in name one row: then no other day of it is in that total. A daily average,
    SUM(level) / COUNT(DISTINCT day), is not a total over days.
    """
    if not any(t.snapshot for t in facts.catalog.tables):
        return []
    scope, errors = facts.scope, []
    for agg in aggregates(scope.expression):
        if not isinstance(agg, exp.Sum):
            continue
        window = window_of(agg)
        by = window.args.get("partition_by") or [] if window else None
        keys = facts.group_keys(scope, ()) or [] if by is None else [facts.node(p, scope, ()) for p in by]
        for row, base, table, column in _levels(facts, agg.this, scope, ()):
            snapshot = table.snapshot
            if snapshot is None:  # `_levels` gives only tables that have one
                continue
            kept_for = [(base, name.lower()) for name in snapshot.per]
            if facts.has(facts.fixed([*keys, *kept_for], row), (row, ROW)):
                continue
            if _per_day(facts, agg, (base, snapshot.date.lower())):
                continue
            errors.append(
                sql_error(
                    "sql.level",
                    f"{table.name}.{column} is a level on a day, and this SUM adds it once for every "
                    f"{snapshot.date}. A total needs one {snapshot.date}: for each period, take its last one in a "
                    f"subquery (MAX({snapshot.date})), join it on {snapshot.date} and group by the subquery's "
                    f"columns; or GROUP BY {snapshot.date}; or divide by COUNT(DISTINCT {snapshot.date}) for a "
                    "daily average",
                )
            )
    return list({e.message: e for e in errors}.values())


def _levels(facts: Facts, e: exp.Expression, scope, path: Path) -> Iterator[tuple[Path, Path, TableSpec, str]]:
    """The levels whose values `e` is made of: the row that holds each, its table's own row, the
    table and the column. In a subquery that groups, the row is the group's."""
    for column in _added(e):
        at, source = (*path, column.table), dict(read_by(scope)).get(column.table)
        if isinstance(source, exp.Table):
            table = facts.tables.get(source.name.lower())
            if table is None or table.snapshot is None:
                continue
            for name in table.snapshot.levels:
                if name.lower() == column.name.lower():
                    yield at, at, table, name
            continue
        query = query_of(source)
        if isinstance(query, exp.Select):
            sides = [(query, source)]
        else:
            sides = [(side.expression, side) for side in getattr(source, "set_operation_scopes", ())]
        names = [name for name, _ in outputs(query)] if query is not None else []
        for i in (i for i, name in enumerate(names) if name == column.name.lower()):
            for select, inner in sides:
                if not isinstance(select, exp.Select):
                    continue
                for row, base, table, name in _levels(facts, outputs(select)[i][1], inner, at):
                    whole = select is not query or collapses(select)
                    yield (at if whole else row), base, table, name


def _added(e: exp.Expression) -> Iterator[exp.Column]:
    """The columns whose values make up `e`: not what a condition reads or a quotient divides by."""
    if isinstance(e, exp.Column):
        yield e
        return
    if isinstance(e, (exp.Count, exp.CountIf, exp.Query, *COMPARES)):
        return
    if isinstance(e, exp.Case):
        parts = [*(i.args.get("true") for i in e.args["ifs"]), e.args.get("default")]
    elif isinstance(e, exp.If):
        parts = [e.args.get("true"), e.args.get("false")]
    elif isinstance(e, (exp.Div, exp.SafeDivide, exp.Window, exp.Filter)):
        parts = [e.this]
    else:
        parts = e.iter_expressions()
    for part in parts:
        if part is not None:
            yield from _added(part)


def _per_day(facts: Facts, agg: exp.Expression, day: tuple[Path, str]) -> bool:
    """This SUM is divided by the number of its days, or of its rows."""
    node = agg
    while node.parent is not None and not isinstance(node.parent, exp.Query):
        parent = node.parent
        if isinstance(parent, (exp.Div, exp.SafeDivide)) and parent.this is node:
            for count in parent.expression.find_all(exp.Count):
                if isinstance(count.this, exp.Star):
                    return True
                counted = count.this.expressions if isinstance(count.this, exp.Distinct) else []
                if counted and facts.has(facts.fixed([facts.node(c, facts.scope, ()) for c in counted], day[0]), day):
                    return True
        node = parent
    return False


# The end of the data

_CLOCK = tuple(
    getattr(exp, name)
    for name in (
        "CurrentDate",
        "CurrentDatetime",
        "CurrentTime",
        "CurrentTimestamp",
        "CurrentTimestampLTZ",
        "Localtime",
        "Localtimestamp",
        "UtcDate",
        "UtcTime",
        "UtcTimestamp",
    )
    if hasattr(exp, name)
)


def clock_errors(tree: exp.Expression, catalog: Catalog) -> list[ValidationError]:
    """A query that reads the clock, when the owner says which day the data ends."""
    if catalog.data_ends is None:
        return []
    named = (c for c in tree.find_all(exp.Cast) if c.to.is_type(*exp.DataType.TEMPORAL_TYPES))
    if tree.find(*_CLOCK) is None and not any(c.this.name.lower() in ("now", "today", "yesterday") for c in named):
        return []
    end = catalog.data_ends.isoformat()
    return [sql_error("sql.clock", f"the data ends on {end}: count back from DATE '{end}', never from today's date")]


# Periods


def period_errors(sql: str, catalog: Catalog) -> list[ValidationError]:
    """Reads of a table that holds many periods in a SELECT that never names its period column.

    Such a query adds every year of a forecast together, or takes the highest of any year, and the
    number looks like an answer. This is about what the question means, not about what the person may
    read, so only a model's query is held to it: value lookups read all the periods.
    """
    periods = {t.name.lower(): (t, t.period) for t in catalog.tables if t.period}
    if not periods:
        return []
    schema = {t.name: {c.name: c.dtype for c in t.columns} for t in catalog.tables}
    try:
        tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
        for table in tree.find_all(exp.Table):
            table.set("db", None)
        tree = qualify(tree, schema=schema, dialect=catalog.sql_dialect, validate_qualify_columns=False)
        scopes = traverse_scope(tree)
    except SqlglotError:  # validate_sql says what is wrong
        return []
    errors = {}
    for scope in scopes:
        named = {(c.table.lower(), c.name.lower()) for c in scope.columns}
        for alias, source in scope.sources.items():
            found = periods.get(source.name.lower()) if isinstance(source, exp.Table) else None
            if found is None:
                continue
            table, period = found
            if (alias.lower(), period.lower()) in named:
                continue
            errors[alias, table.name] = sql_error(
                "sql.period",
                f"{table.name} has rows for many values of {period}, and the SELECT that reads it as {alias} "
                f"does not say which it means. Filter {alias}.{period} to what the question asks for, or GROUP BY "
                "it; a question about all of them together names the range",
            )
    return list(errors.values())


# Metrics


def metric_ids(tree: exp.Expression) -> dict[str, list[exp.Anonymous]]:
    """Each METRIC(id) of a query, by id."""
    found: dict[str, list[exp.Anonymous]] = {}
    for call in tree.find_all(exp.Anonymous):
        if str(call.this).lower() == "metric" and len(call.expressions) == 1:
            found.setdefault(call.expressions[0].name.lower(), []).append(call)
    return found


def fill_metrics(tree: exp.Expression, catalog: Catalog) -> list[ValidationError]:
    """Put the owner's formula in place of each METRIC(id), over its table in the same SELECT."""
    formulas = {m.id: m for m in catalog.metrics if m.kind == "formula"}
    if not formulas:
        return []
    errors = []
    for name, calls in metric_ids(tree).items():
        metric = formulas.get(name)
        if metric is None:
            errors.append(sql_error("sql.metric", f"there is no METRIC({name}); the metrics are {', '.join(formulas)}"))
            continue
        for call in calls:
            select, wrong = call.find_ancestor(exp.Select), None
            from_ = select.args.get("from_") or select.args.get("from") if select is not None else None
            read = [j.this for j in ([from_] if from_ else []) + (select.args.get("joins") or [] if select else [])]
            tables = [t for t in read if isinstance(t, exp.Table) and t.name.lower() == str(metric.source).lower()]
            formula = sqlglot.parse_one(metric.formula, read=catalog.sql_dialect)
            whole = call  # with the FILTER or OVER around it
            while isinstance(whole.parent, (exp.Filter, exp.Window)) and whole.parent.this is whole:
                whole = whole.parent
            if len(tables) != 1:
                wrong = f"needs {metric.source} once in the FROM of the SELECT it is in"
            else:
                wrong = _misplaced(whole, formula, whole is not call)
            if wrong:
                errors.append(sql_error("sql.metric", f"METRIC({name}) {wrong}"))
                continue
            for column in list(formula.find_all(exp.Column)):
                column.set("table", exp.to_identifier(tables[0].alias_or_name, quoted=True))
            if whole is not call:  # each total of the formula takes it
                formula = formula.transform(lambda n: _around(whole, call, n) if isinstance(n, exp.AggFunc) else n)
            elif call.parent is select and call.arg_key == "expressions":
                formula = exp.alias_(formula, name, quoted=True)
            whole.replace(formula if isinstance(formula, exp.Alias) else exp.Paren(this=formula))
    return errors


def _around(whole: exp.Expression, call: exp.Expression, total: exp.Expression) -> exp.Expression:
    """The FILTER and OVER that `whole` puts around `call`, put around `total`."""
    if whole is call:
        return total.copy()
    copy = whole.copy()
    copy.set("this", _around(whole.this, call, total))
    return copy


def _misplaced(node: exp.Expression, formula: exp.Expression, wrapped: bool) -> str | None:
    """Why the formula cannot stand here: a total has its places, a value of each row stands anywhere."""
    if formula.find(exp.AggFunc) is None:
        return "is a value of each row: it takes no FILTER or OVER" if wrapped else None
    while not isinstance(node, exp.Select):
        node = node.parent
        if isinstance(node, exp.AggFunc) and window_of(node) is None:
            return "is a total already: give it FILTER (WHERE ...), or aggregate it in a query around this one"
        if isinstance(node, (exp.Where, exp.Join, exp.Group)):
            return "is a total: compare it in HAVING, or in a query around this one"
    return None


def with_metrics(sql: str, catalog: Catalog) -> tuple[str, list[ValidationError], frozenset[str]]:
    """The model's SQL with the formulas in, what is wrong with it, and the metrics it used."""
    if not any(m.kind == "formula" for m in catalog.metrics):
        return sql, [], frozenset()
    try:
        tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    except SqlglotError:  # validate_sql says what is wrong
        return sql, [], frozenset()
    used = frozenset(metric_ids(tree))
    if not used:
        return sql, [], used
    errors = fill_metrics(tree, catalog)
    return tree.sql(dialect=catalog.sql_dialect), errors, used
