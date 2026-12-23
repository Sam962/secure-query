"""Render a LogicalPlan back into plain English.

Validation proves a plan is *safe*; it cannot prove the plan answers the
question that was asked. A plan that averages the wrong column, groups at the
wrong grain, or silently drops a filter is just as valid as a correct one, and
the compiled SQL is not something most users will read.

This module closes that gap by describing the plan in words the person who
asked the question can confirm or reject. It is deterministic — no model call —
so the explanation can never drift from the SQL that actually runs.

The rendering deliberately states the *grain* of every aggregate ("averaged
across Invoice rows") because averaging per-invoice when the user meant
per-customer is the most common silent error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

import sqlglot
from sqlglot import exp

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.compile import CompiledQuery
from secure_query.kernel.logical_plan import (
    Aggregation,
    ColumnRef,
    Filter,
    GroupBy,
    LiteralValue,
    LogicalPlan,
    TimeBucket,
)
from secure_query.kernel.sql_validate import _limit_value, sort_keys

_COMPARISONS = {
    "eq": "is",
    "ne": "is not",
    "lt": "is less than",
    "lte": "is at most",
    "gt": "is greater than",
    "gte": "is at least",
}

_AGG_PHRASES = {
    "count": "number of",
    "count_distinct": "number of distinct",
    "sum": "sum of",
    "avg": "average of",
    "min": "smallest",
    "max": "largest",
}


def explain_plan(plan: LogicalPlan, catalog: Catalog | None = None) -> str:
    """Describe what `plan` computes, one clause per line.

    Passing `catalog` adds the concrete column list for list intents, so the
    reader can see exactly which fields come back (and that PII ones do not).
    """
    lines = [_describe_source(plan)]

    if plan.filters:
        lines.append("Keeps only rows where " + _join_clauses(plan.filters) + ".")

    for agg in plan.aggregations:
        lines.append(_describe_aggregation(agg, plan))

    lines.append(_describe_grain(plan, catalog))

    if plan.having:
        clauses = [f"{h.alias} {_COMPARISONS[h.op]} {_value(h.value)}" for h in plan.having]
        lines.append("Then keeps only groups where " + _join_words(clauses, conjunction="and") + ".")

    if plan.order_by:
        lines.append("Sorted by " + _describe_ordering(plan) + ".")

    if plan.limit is not None:
        lines.append(f"Returns at most {plan.limit} rows.")

    return "\n".join(lines)


def _describe_source(plan: LogicalPlan) -> str:
    text = f"Reads {plan.source}"
    for join in plan.joins:
        if join.kind == "cross":
            text += f", combined with every row of {join.right_table}"
            continue
        conditions = " and ".join(
            f"{_column(c.left)} = {_column(c.right)}" for c in join.conditions
        )
        text += f", matched to {join.right_table} where {conditions}"
    return text + "."


def _describe_aggregation(agg: Aggregation, plan: LogicalPlan) -> str:
    phrase = _AGG_PHRASES[agg.fn]
    if agg.column is None:
        subject = f"rows in {plan.source}"
        grain = ""
    else:
        subject = _column(agg.column)
        # Naming the table the values come from is what exposes a wrong grain,
        # e.g. "averaged across Invoice rows" when the user meant per customer.
        grain = f", computed across {agg.column.table_id} rows"
    return f'Computes the {phrase} {subject}{grain}, reported as "{agg.alias}".'


def _describe_grain(plan: LogicalPlan, catalog: Catalog | None) -> str:
    if plan.group_by is not None and _has_grouping(plan.group_by):
        keys = [_column(col) for col in plan.group_by.columns]
        keys += [_describe_bucket(bucket) for bucket in plan.group_by.time_buckets]
        return "Returns one row per " + _join_words(keys) + "."

    if plan.aggregations:
        return "Returns a single row summarising everything above."

    if catalog is not None:
        from secure_query.kernel.validate import safe_projection

        columns = [col.column_id for col in safe_projection(plan, catalog)]
        if columns:
            return "Returns one row per matching record, with: " + ", ".join(columns) + "."
    return "Returns one row per matching record."


def _describe_bucket(bucket: TimeBucket) -> str:
    return f"{bucket.grain} of {_column(bucket.column)}"


def _describe_ordering(plan: LogicalPlan) -> str:
    parts = []
    for order in plan.order_by:
        target = order.alias if order.alias is not None else _column(order.column)
        direction = "highest first" if order.direction == "desc" else "lowest first"
        parts.append(f"{target} ({direction})")
    return ", then ".join(parts)


def _join_clauses(filters: list[Filter]) -> str:
    return _join_words([_describe_filter(f) for f in filters], conjunction="and")


def _describe_filter(filt: Filter) -> str:
    column = _column(filt.column)
    op = filt.op

    if op in _COMPARISONS:
        return f"{column} {_COMPARISONS[op]} {_value(filt.value)}"
    if op == "in":
        return f"{column} is one of {_join_words([_value(v) for v in filt.values], 'or')}"
    if op == "not_in":
        return f"{column} is none of {_join_words([_value(v) for v in filt.values], 'or')}"
    if op == "between":
        return f"{column} is between {_value(filt.low)} and {_value(filt.high)}"
    if op == "is_null":
        return f"{column} is empty"
    if op == "not_null":
        return f"{column} is not empty"
    if op == "like":
        return f"{column} matches the pattern {_value(filt.pattern)}"
    return f"{column} {op}"


def _value(value: ColumnRef | LiteralValue) -> str:
    if isinstance(value, ColumnRef):
        return _column(value)
    if value.type == "string":
        return f"'{value.value}'"
    return str(value.value)


def _column(ref: ColumnRef | None) -> str:
    if ref is None:
        return "?"
    return f"{ref.table_id}.{ref.column_id}"


def _has_grouping(group_by: GroupBy) -> bool:
    return bool(group_by.columns or group_by.time_buckets)


def _join_words(items: list[str], conjunction: str = "and") -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} {conjunction} {items[-1]}"


# --- What two readings of one question disagree on (PLAN 17.2) ---

_TESTS = {  # as written, and under NOT
    exp.EQ: ("is", "is not"), exp.NEQ: ("is not", "is"), exp.In: ("is", "is not"),
    exp.GT: ("is above", "is at most"), exp.LTE: ("is at most", "is above"),
    exp.LT: ("is below", "is at least"), exp.GTE: ("is at least", "is below"),
    exp.Like: ("matches", "does not match"), exp.ILike: ("matches", "does not match"),
    exp.Is: ("has no value", "has a value"),
}  # fmt: skip
_PATTERNS = {  # LIKE, by whether the text has a % before and after it
    (True, True): ("contains", "does not contain"), (False, False): ("is", "is not"),
    (False, True): ("starts with", "does not start with"), (True, False): ("ends with", "does not end with"),
}  # fmt: skip
_TOTALS = {exp.Sum: "the total of", exp.Avg: "the average of", exp.Min: "the lowest", exp.Max: "the highest"}
_COMPUTED = "a value computed from"


def explain_difference(one: CompiledQuery, other: CompiledQuery, dialect: str) -> list[tuple[str, str]]:
    """What two queries for one question disagree on: at most two (kind, sentence) pairs, the
    most telling first, or [] when nothing can be named.

    A person acts on these sentences, so each is read off both queries and true of both. Only a
    plain SELECT over catalog tables is compared: in a UNION or over a derived table, a clause
    does not say what the answer contains.
    """
    a, b = (sqlglot.parse_one(query.sql, read=dialect) for query in (one, other))
    if not (_is_plain(a) and _is_plain(b)):
        return []
    found = [("unmatched_rows", said) for said in (*_kept_rows(a, b), *_kept_rows(b, a))]
    found += _filters(a, b, dialect)
    ranks, shows = [_ranking(t, dialect) for t in (a, b)], [_outputs(t, dialect) for t in (a, b)]
    # An output the query also ranks by may be the kernel's addition; the ranking says it.
    only = [
        [said for key, said in mine.items() if key not in theirs and key not in {k for k, _, _ in rank or ()}]
        for mine, theirs, rank in ((*shows, ranks[0]), (*reversed(shows), ranks[1]))
    ]
    found += _versus("columns", "shows", *map(_join_words, only))
    limits = [None if q.row_cap is not None else _limit_value(t) for q, t in ((one, a), (other, b))]
    if any(limits) and None not in ranks and [r[:2] for r in ranks[0]] != [r[:2] for r in ranks[1]]:
        words = [[f"{said} ({way} first)" for _, way, said in rank] for rank in ranks]
        found += _versus("ranking", "ranks by", *(_join_words(w, "then") for w in words))
    if limits[0] != limits[1]:
        found += _versus("row_limit", "stops at", *(f"{n} row{'s' * (n != 1)}" if n else "" for n in limits))
    grains = [_join_words([_words(g, dialect) for g in t.args["group"].expressions]) if t.args.get("group") else "" for t in (a, b)]
    counted = any(e.find(exp.AggFunc) for t in (a, b) for e in t.expressions)
    if not any(grains) and not counted and bool(a.args.get("distinct")) != bool(b.args.get("distinct")):
        found.append(("duplicates", "Only one reading drops duplicate rows."))
    if not found and all(grains) and grains[0] != grains[1]:
        found += _versus("grouping", "has a row for each", *grains)
    if not found and all("count" in s for s in shows):  # COUNT(*) against COUNT(column)
        found += _versus("columns", "shows", *(s["count"] for s in shows))
    if not found:
        names = [{table.name for table in t.find_all(exp.Table)} for t in (a, b)]
        found += _versus("tables", "uses", _join_words(sorted(names[0] - names[1])), _join_words(sorted(names[1] - names[0])))
    return found[:2]


def _versus(kind: str, verb: str, one: str, other: str) -> list[tuple[str, str]]:
    if one == other:
        return []
    if not one or not other:
        return [(kind, f"Only one reading {verb} {one or other}.")]
    for suffix in (" as a number", " as a date"):  # one column, read two ways
        if one == other + suffix:
            other += " as stored"
        elif other == one + suffix:
            one += " as stored"
    return [(kind, f"One reading {verb} {one}; the other {verb} {other}.")]


def _sources(tree: exp.Select) -> list[tuple[exp.Expression, str | None]]:
    """The outer query's tables, each with its join side ("" is an inner join, None the first)."""
    first = tree.args.get("from_") or tree.args.get("from")
    return [(first.this, None)] + [(j.this, j.side.upper()) for j in tree.args.get("joins") or []]


def _is_plain(tree: exp.Expression) -> bool:
    return (
        isinstance(tree, exp.Select)
        and bool(tree.args.get("from_") or tree.args.get("from"))
        and tree.find(exp.With) is None
        and all(isinstance(source, exp.Table) for source, _ in _sources(tree))
    )


def _kept_rows(tree: exp.Select, other: exp.Select) -> list[str]:
    """Rows without a match that this query's LEFT JOINs keep and the other's joins drop."""
    mine, theirs = _sources(tree), _sources(other)
    if {side for _, side in mine + theirs} - {None, "", "LEFT"}:
        return []
    needed = {source.name for source, side in theirs if side != "LEFT"}
    # A condition on the joined table, or an inner join through it, drops those rows again.
    narrowed = [tree.args.get("where"), tree.args.get("having")]
    narrowed += [j for j in tree.args.get("joins") or [] if not j.side]
    used = {column.table for clause in narrowed if clause is not None for column in clause.find_all(exp.Column)}
    first = mine[0][0].name
    lacking = [
        source.name for source, side in mine
        if side == "LEFT" and source.alias_or_name not in used and source.name in needed - {first}
    ]  # fmt: skip
    return [f"Only one reading includes {first} rows that have no {_join_words(lacking, 'or')}."] if lacking else []


def _filters(a: exp.Select, b: exp.Select, dialect: str) -> list[tuple[str, str]]:
    """What only one of the two requires of its rows."""
    outer = [_conditions([t.args[k] for k in ("where", "having") if t.args.get(k)], dialect) for t in (a, b)]
    anywhere = [_conditions(t.find_all(exp.Where, exp.Having, exp.Join), dialect) for t in (a, b)]  # nested, too
    only = [
        {key: c for key, c in mine.items() if c[0] and key not in theirs}
        for mine, theirs in ((outer[0], anywhere[1]), (outer[1], anywhere[0]))
    ]
    said = [_join_words([words for words, _ in side.values()]) for side in only]
    if bool(said[0]) != bool(said[1]):
        one = 0 if said[0] else 1
        mine = {column for _, columns in only[one].values() for column in columns}
        others = [c for key, c in anywhere[1 - one].items() if key not in anywhere[one]]
        others += _conditions((a, b)[1 - one].find_all(exp.If), dialect).values()  # a CASE filters no row
        tested = sorted(mine & {column for _, columns in others for column in columns})
        if tested:  # in a nested query, a CASE, or a way that has no words here
            return [("filter", f"One reading requires that {said[one]}; the other tests {_join_words(tested)} another way.")]
    return _versus("filter", "requires that", *said)


def _conditions(clauses: Iterable[exp.Expression], dialect: str) -> dict[str, tuple[str, frozenset[str]]]:
    """The AND-ed conditions of these clauses: a key to compare by, then the words ("" for none) and
    the columns tested. Joins on a key are left out, and letter case is no difference."""
    found = {}
    for clause in clauses:
        condition = clause.args.get("on") if isinstance(clause, exp.Join) else clause.this
        for c in condition.flatten() if isinstance(condition, exp.And) else [condition]:
            c = c.unnest() if c is not None else exp.true()
            if isinstance(c, exp.EQ) and c.this.find(exp.Column) and c.expression.find(exp.Column) and not c.find(exp.Select):
                continue
            bounds = [c]
            if isinstance(c, exp.Between):
                bounds = [exp.GTE(this=c.this, expression=c.args["low"]), exp.LTE(this=c.this, expression=c.args["high"])]
            for bound in bounds:
                said = _condition(bound, dialect)
                found[said.lower() or bound.sql(dialect=dialect)] = (said, _columns(bound))
    return found


def _columns(node: exp.Expression) -> frozenset[str]:
    return frozenset(column.name for column in node.find_all(exp.Column))


def _outputs(tree: exp.Select, dialect: str) -> dict[str, str]:
    """What the query shows: a key to compare by, and its words."""
    tables = {source.alias_or_name: source.name for source, _ in _sources(tree)}
    shown = {}
    for output in tree.expressions:
        node, said = output.unalias(), _words(output, dialect)
        column = node.find(exp.Column)
        if column is not None and said == column.name and column.table in tables:
            said = f"{said} from {tables[column.table]}"
        shown[_key(node, said)] = said
    return shown


def _key(node: exp.Expression, said: str) -> str:
    return "count" if isinstance(node, exp.Count) and not isinstance(node.this, exp.Distinct) else said


def _ranking(tree: exp.Select, dialect: str) -> list[tuple[str, str, str]] | None:
    """What the query ranks by, as (key, direction, words), without the kernel's tie-breakers
    (output positions); None when it cannot be read."""
    own = tree.copy()
    order = own.args.get("order")
    if order is None:
        return []
    order.set("expressions", [o for o in order.expressions if not isinstance(o.this, exp.Literal)])
    ways = ["highest" if o.args.get("desc") else "lowest" for o in order.expressions]
    keys = sort_keys(own) if ways else []
    if keys is None or len(keys) != len(ways):
        return None
    return [(_key(k, _words(k, dialect)), way, _words(k, dialect)) for k, way in zip(keys, ways)]


def _condition(node: exp.Expression, dialect: str) -> str:
    """A condition in words, or "" when it has none (a nested query, a comparison of columns)."""
    node = node.unnest()
    if isinstance(node, (exp.And, exp.Or)):
        parts = [_condition(n, dialect) for n in node.flatten()]
        return ("either " * isinstance(node, exp.Or) + f" {node.key} ".join(parts)) if all(parts) else ""
    negated = isinstance(node, exp.Not)
    test = node.this.unnest() if negated else node
    if type(test) not in _TESTS or test.find(exp.Select):
        return ""
    negated ^= bool(test.args.get("negate"))  # sqlglot keeps the NOT of NOT LIKE here
    subject, says = _words(test.this, dialect), _TESTS[type(test)][negated]
    if isinstance(test, exp.Is):
        return f"{subject} {says}" if isinstance(test.expression, exp.Null) else ""
    values = test.expressions if isinstance(test, exp.In) else [test.expression]
    values = [v.this if isinstance(v, exp.Cast) else v for v in values]  # DATE '2020-01-01'
    if not values or not all(isinstance(v, (exp.Literal, exp.Neg, exp.Boolean)) for v in values):
        return ""
    if isinstance(test, (exp.Like, exp.ILike)) and (pattern := re.fullmatch(r"(%?)([^%_]+)(%?)", values[0].name)):
        before, text, after = pattern.groups()
        says = _PATTERNS[bool(before), bool(after)][negated]
        values = [exp.Literal.string(text)]
    return f"{subject} {says} {_join_words(['empty' if v.is_string and not v.name else v.sql() for v in values], 'or')}"


def _words(node: exp.Expression, dialect: str) -> str:
    node = node.unalias().unnest()
    if isinstance(node, exp.Column):
        return node.name
    if isinstance(node, (exp.Trim, exp.Lower, exp.Upper)) or (
        isinstance(node, exp.Coalesce) and all(isinstance(e, exp.Literal) for e in node.expressions)
    ):
        return _words(node.this, dialect)
    if isinstance(node, exp.Case) and all(isinstance(i.args.get("true"), exp.Null) for i in node.args["ifs"]):
        if node.args.get("default") is not None:
            return _words(node.args["default"], dialect)  # the kernel's missing-value markers
    if isinstance(node, exp.Cast):
        said, kind = _words(node.this, dialect), node.to.this
        how = " as a number" if kind in exp.DataType.NUMERIC_TYPES else " as a date" if kind in exp.DataType.TEMPORAL_TYPES else ""
        return said if said.startswith(_COMPUTED) or said.endswith(how) else said + how
    if isinstance(node, exp.Count) and isinstance(node.this, (exp.Star, exp.Literal)):
        return "the number of rows"
    if isinstance(node, exp.Count):
        counted = node.this.expressions if isinstance(node.this, exp.Distinct) else [node.this]
        if all(isinstance(c, exp.Column) for c in counted):
            different = "different " if isinstance(node.this, exp.Distinct) else ""
            return f"the number of {different}{_join_words([c.name for c in counted])} values"
    if type(node) in _TOTALS:
        said = _words(node.this, dialect)
        return said if said.startswith(_COMPUTED) else f"{_TOTALS[type(node)]} {said}"
    columns = list(dict.fromkeys(column.name for column in node.find_all(exp.Column, bfs=False)))
    if isinstance(node, (exp.DPipe, exp.Concat)) and len(columns) > 1:
        return f"{_join_words(columns)} in one column"
    if isinstance(node, (exp.Literal, exp.Neg, exp.Boolean, exp.Null)):
        return node.sql(dialect=dialect)
    return f"{_COMPUTED} {_join_words(columns) or 'the data'}"
