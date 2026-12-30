"""Ground string literals in model-written SQL against stored values.

The model never sees row data, so it guesses how values are stored: 'Jetblue
Airways' for 'JetBlue Airways', 'North Carolina' for 'NorthCarolina', 'Europe'
for 'europe'. Each guess filters to an empty, confidently wrong answer.

For each `column = 'literal'` / `column IN (...)` on a string column, one bounded
lookup finds stored values that contain the literal's words. The lookup goes
through validate_sql, so principal row filters and PII rules apply to it. When
the literal is not stored and exactly one stored value equals it ignoring case,
spacing and punctuation, the literal is replaced. Stored values are never sent
to the model; any other outcome leaves the SQL as written.

`unmatched_literals` reports literals no stored value equals, and `unmatched_filters` LIKE
patterns and numbers no row meets. On Spider dev and
test (about 860 answers) every such answer was a real error, so the planner
spends its repair round on them and refuses if one is left. The model is told
only which other column of the table stores its own literal (`stored_elsewhere`);
the person asking is shown close stored values (`similar_stored`).
`case_insensitive_like` makes LIKE patterns ignore case, as users mean "contains".
`missing_as_null` reads a text column's 'null' or '' as missing when it is cast to a number.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.filters import Filter
from secure_query.kernel.grain import join_column
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.sql_validate import validate_sql

ValueProbe = Callable[[CompiledQuery], Sequence[tuple[Any, ...]]]
"""Runs a compiled lookup query read-only and returns its rows."""

_MAX_LITERALS = 5
_MAX_CANDIDATES = 50
_MAX_COLUMNS = 8


def ground_literals(
    sql: str, catalog: Catalog, probe: ValueProbe, *, row_filters: Sequence[Filter] = ()
) -> str:
    """`sql` with mis-spelled string literals replaced by the one stored value they name."""
    replacements: dict[str, str | None] = {}
    for table, column, value, folded in _string_literals(sql, catalog)[:_MAX_LITERALS]:
        stored = None if folded else _lookup(table, column, value, catalog, probe, row_filters)
        same = {s for s in stored or () if _norm(s) == _norm(value)}
        target = same.pop() if stored is not None and value not in stored and len(same) == 1 else None
        # A literal is replaced wherever it occurs, so every column it is compared with has to
        # ground it the same way; stored as written in one of them, it stays.
        replacements[value] = target if replacements.get(value, target) == target else None
    replacements = {k: v for k, v in replacements.items() if v is not None}
    if not replacements:
        return sql
    tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    for literal in list(tree.find_all(exp.Literal)):
        if literal.is_string and literal.this in replacements:
            literal.replace(exp.Literal.string(replacements[literal.this]))
    return tree.sql(dialect=catalog.sql_dialect)


def unmatched_literals(
    sql: str, catalog: Catalog, probe: ValueProbe, *, row_filters: Sequence[Filter] = ()
) -> list[tuple[str, str, str]]:
    """(table, column, literal) for string literals that no stored value equals.

    A literal under NOT is left out: excluding a value nothing has changes no answer.
    """
    return [
        (table, column, value)
        for table, column, value, folded in _string_literals(sql, catalog, negated=False)[:_MAX_LITERALS]
        if (stored := _lookup(table, column, value, catalog, probe, row_filters)) is not None
        and value not in ({s.strip().lower() for s in stored} if folded else stored)
    ]


def unmatched_filters(
    sql: str, catalog: Catalog, probe: ValueProbe, *, row_filters: Sequence[Filter] = ()
) -> list[tuple[str, str, str, str]]:
    """(table, column, operator, value) for a LIKE pattern or a number that no row meets.

    A pattern on a text column that matches nothing ('%Fairfax County%' where 'FAIRFAX CO
    SCHS' is stored), or a number no row of a numeric column holds (2017 where years are
    stored as 17), filters to a confidently empty answer, as an unstored literal does. Only
    a WHERE condition joined by AND counts: under OR or NOT, or in a CASE, a value nothing
    has empties nothing. One bounded lookup each, through validate_sql.
    """
    found: list[tuple[str, str, str, str]] = []
    qualified = sqlglot.parse_one(validate_sql(sql, catalog).compiled.sql, read=catalog.sql_dialect)
    for scope in traverse_scope(qualified):
        tables = {alias: source.name for alias, source in scope.sources.items() if isinstance(source, exp.Table)}
        for node in scope.expression.find_all(exp.Like, exp.ILike, exp.EQ):
            if not _conjunct_of_where(node) or node.args.get("negate"):  # NOT LIKE: matching nothing empties nothing
                continue
            col, lit = node.this, node.expression
            if isinstance(node, exp.EQ) and isinstance(lit, exp.Column):
                col, lit = lit, col
            if not (isinstance(col, exp.Column) and isinstance(lit, exp.Literal)) or col.table not in tables:
                continue
            spec = catalog.get_column(tables[col.table], col.name)
            text = isinstance(node, (exp.Like, exp.ILike))
            if spec is None or (spec.dtype == "str") != text or lit.is_string != text or not lit.this.strip():
                continue
            key = (tables[col.table], spec.name, "=" if not text else node.key.upper(), lit.this)
            if key not in found:
                found.append(key)
    return [f for f in found[:_MAX_LITERALS] if _no_row_meets(*f, catalog, probe, row_filters)]


def _conjunct_of_where(node: exp.Expression) -> bool:
    """Does no row meeting `node` empty the answer? A WHERE condition joined by AND only, in a
    query that is not under NOT, OR or CASE, nor one side of a UNION, INTERSECT or EXCEPT."""
    parent = node.parent
    while isinstance(parent, (exp.And, exp.Paren)):
        parent = parent.parent
    return isinstance(parent, exp.Where) and parent.find_ancestor(exp.Not, exp.Or, exp.Case, exp.SetOperation) is None


def _no_row_meets(
    table: str, column: str, operator: str, value: str, catalog: Catalog, probe: ValueProbe, row_filters: Sequence[Filter]
) -> bool:
    col = exp.column(column, table=table, quoted=True)
    lit = exp.Literal.number(value) if operator == "=" else exp.Literal.string(value)
    test = {"=": exp.EQ, "LIKE": exp.Like, "ILIKE": exp.ILike}[operator](this=col.copy(), expression=lit)
    query = exp.select(col).from_(exp.table_(table, quoted=True)).where(test).limit(1)
    try:
        compiled = validate_sql(query.sql(dialect=catalog.sql_dialect), catalog, row_filters=row_filters).compiled
        return not probe(compiled)
    except Exception:  # noqa: BLE001 — a failed lookup leaves the filter as written
        return False


def stored_elsewhere(
    table: str, column: str, value: str, catalog: Catalog, probe: ValueProbe, *, row_filters: Sequence[Filter] = ()
) -> list[str]:
    """Other string columns of `table` that store `value` (ignoring case and punctuation)."""
    others = [c.name for c in catalog.table_map()[table].columns if c.dtype == "str" and c.name != column]
    return [
        other
        for other in others[:_MAX_COLUMNS]
        if any(_norm(s) == _norm(value) for s in _lookup(table, other, value, catalog, probe, row_filters) or ())
    ]


def similar_stored(
    table: str, column: str, value: str, catalog: Catalog, probe: ValueProbe, *, row_filters: Sequence[Filter] = ()
) -> list[str]:
    """Up to three stored values of table.column that contain the literal's words, shortest first."""
    stored = _lookup(table, column, value, catalog, probe, row_filters) or ()
    return sorted(stored, key=lambda s: (len(s), s))[:3]


def case_insensitive_like(sql: str, catalog: Catalog) -> str:
    """Rewrite `x LIKE 'pattern'` as ILIKE: a user asking what contains a word means any case."""
    tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    likes = [like for like in tree.find_all(exp.Like) if isinstance(like.expression, exp.Literal)]
    if not likes:
        return sql
    for like in likes:
        like.replace(exp.ILike(**like.copy().args))  # every argument: sqlglot keeps the NOT of NOT LIKE in one
    return tree.sql(dialect=catalog.sql_dialect)


_NULLS_FIRST = re.compile(r"\bNULLS\s+FIRST\b", re.IGNORECASE)

# How exported text commonly writes "no value" (pandas reads the same strings as missing).
_MISSING_MARKERS = ("", "null", "none", "nan", "n/a", "na")
_READ_AS = (*exp.DataType.NUMERIC_TYPES, *exp.DataType.TEMPORAL_TYPES)


def missing_as_null(sql: str, catalog: Catalog) -> str:
    """A text column read as a number or a date reads a missing-value marker as missing.

    Text columns often hold numbers and write a missing one as 'null', '' or 'N/A'. A CAST
    then fails on the first marker and the question is refused, although every other row is
    readable. Before such a cast a marker becomes NULL, as it would be in a numeric column;
    any other text that is not a number still fails, so nothing is guessed. In a join's ON
    the cast becomes TRY_CAST instead: text that is not a number can equal no number key, so
    its row joins nothing, as a missing key would.
    """
    tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    changed = False
    for scope in traverse_scope(tree):
        tables = {
            alias.lower(): source.name
            for alias, source in scope.sources.items()
            if isinstance(source, exp.Table)
        }
        for col in scope.columns:
            cast = col.parent
            if type(cast) is not exp.Cast or cast.this is not col or not cast.to.is_type(*_READ_AS):
                continue
            if _dtype(col, tables, catalog) != "str":
                continue
            if _join_key_side(cast):
                cast.replace(exp.TryCast(this=col.copy(), to=cast.to.copy()))
            else:
                text = exp.Cast(this=col.copy(), to=exp.DataType.build("VARCHAR"))  # a TIME catalogued as text
                col.replace(
                    exp.Case(
                        this=exp.Lower(this=exp.Trim(this=text)),
                        ifs=[exp.If(this=exp.Literal.string(m), true=exp.Null()) for m in _MISSING_MARKERS],
                        default=col.copy(),
                    )
                )
            changed = True
    return tree.sql(dialect=catalog.sql_dialect) if changed else sql


def _dtype(col: exp.Column, tables: dict[str, str], catalog: Catalog) -> str | None:
    """The catalog type of a column of this scope's tables; None when it cannot be told."""
    names = [tables.get(col.table.lower())] if col.table else list(tables.values())
    specs = {t.name.lower(): t for t in catalog.tables}
    found = [
        c.dtype
        for name in names
        if name and (spec := specs.get(name.lower()))
        for c in spec.columns
        if c.name.lower() == col.name.lower()
    ]
    return found[0] if len(found) == 1 else None


def _join_key_side(cast: exp.Expression) -> bool:
    """`cast` is one side of an equality the validator takes for a join key.

    That is an integer cast compared with a column of another table, AND-ed into a JOIN's ON;
    the validator approves it only on a catalog join key. A filter in the ON (`CAST(level AS
    DOUBLE) = 12`), or a comparison it does not take for a key (`CAST(level AS DOUBLE) =
    s.threshold`, two columns of one table), is not one: its text that is not a number should
    still fail, not drop rows.
    """
    eq = cast.parent
    if not isinstance(eq, exp.EQ) or join_column(cast) is cast:
        return False
    other = join_column(eq.expression if eq.this is cast else eq.this)
    if not isinstance(other, exp.Column) or (other.table and other.table == cast.this.table):
        return False
    node = eq
    while isinstance(node.parent, (exp.And, exp.Paren)):
        node = node.parent
    return node.arg_key == "on" and isinstance(node.parent, exp.Join)


def nulls_last(sql: str, catalog: Catalog) -> str:
    """Sort NULLs last in both directions on every engine, as DuckDB does.

    Databricks and SQLite put NULLs first in an ascending sort, so "the lowest X"
    (`ORDER BY x LIMIT 1`) would answer a row that has no X. A query that asks for
    NULLS FIRST keeps it.
    """
    if _NULLS_FIRST.search(sql):
        return sql
    tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    first = [o for o in tree.find_all(exp.Ordered) if o.args.get("nulls_first")]
    if not first:
        return sql
    for ordered in first:
        ordered.set("nulls_first", False)
    return tree.sql(dialect=catalog.sql_dialect)


def show_ranking_measure(sql: str, catalog: Catalog) -> str:
    """A ranked or thresholded answer shows the number it was ranked by.

    `SELECT name ... GROUP BY name ORDER BY COUNT(*) DESC LIMIT 1` names a winner but hides
    the count that made it win. Add each aggregate expression the outer ORDER BY sorts by,
    and each aggregate HAVING tests, that the SELECT list lacks. Grouped queries only, so
    the answer gains a column and never a row. It does not depend on the model or the
    prompt, and the result is validated like any other SQL.
    """
    tree = sqlglot.parse_one(sql, read=catalog.sql_dialect)
    if not isinstance(tree, exp.Select) or not tree.args.get("group") or tree.args.get("distinct"):
        return sql

    def own_aggregate(node: exp.Expression) -> bool:
        return node.find_ancestor(exp.Select) is tree and node.find_ancestor(exp.Window) is None

    order, having = tree.args.get("order"), tree.args.get("having")
    candidates = [o.this for o in (order.expressions if order is not None else ())]
    if having is not None:
        candidates += [a for a in having.find_all(exp.AggFunc) if a.find_ancestor(exp.AggFunc) is None]
    shown = {(p.this if isinstance(p, exp.Alias) else p).sql() for p in tree.expressions}
    names = {p.alias_or_name.lower() for p in tree.expressions}
    added = False
    for expr in candidates:
        if expr.sql() in shown or not any(own_aggregate(a) for a in expr.find_all(exp.AggFunc)):
            continue
        shown.add(expr.sql())
        columns = list(expr.find_all(exp.Column))
        base = expr.key if isinstance(expr, exp.AggFunc) else "ranked_by"
        name = f"{base}_{columns[0].name}".lower() if len(columns) == 1 else base
        while name in names:
            name += "_"
        names.add(name)
        tree.select(exp.alias_(expr.copy(), name, quoted=True), copy=False)
        added = True
    return tree.sql(dialect=catalog.sql_dialect) if added else sql


def _norm(value: Any) -> str:
    return re.sub(r"[^0-9a-z]", "", str(value).lower())


def _string_literals(sql: str, catalog: Catalog, *, negated: bool = True) -> list[tuple[str, str, str, bool]]:
    """(table, column, literal, folded) for equality / IN predicates on catalog string columns.

    `folded` marks a column compared through LOWER, UPPER or TRIM: the literal then has to
    equal a stored value ignoring case and outer spaces, and is never rewritten.
    """
    qualified = sqlglot.parse_one(validate_sql(sql, catalog).compiled.sql, read=catalog.sql_dialect)
    found: list[tuple[str, str, str, bool]] = []
    for scope in traverse_scope(qualified):
        tables = {
            alias: source.name
            for alias, source in scope.sources.items()
            if isinstance(source, exp.Table)
        }
        pairs: list[tuple[exp.Expression, exp.Expression]] = []
        for eq in scope.expression.find_all(exp.EQ):
            if negated or eq.find_ancestor(exp.Not) is None:
                pairs += [(eq.this, eq.expression), (eq.expression, eq.this)]
        for in_ in scope.expression.find_all(exp.In):
            if negated or in_.find_ancestor(exp.Not) is None:
                pairs += [(in_.this, v) for v in in_.expressions]
        for col, lit in pairs:
            folded = False
            while isinstance(col, (exp.Lower, exp.Upper, exp.Trim)):
                col, folded = col.this, True
            if not (isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string):
                continue
            table = tables.get(col.table)
            spec = catalog.get_column(table, col.name) if table else None
            if table and spec is not None and spec.dtype == "str" and lit.this.strip():
                key = (table, spec.name, lit.this.strip().lower() if folded else lit.this, folded)
                if key not in found:
                    found.append(key)
    return found


def _lookup(
    table: str,
    column: str,
    value: str,
    catalog: Catalog,
    probe: ValueProbe,
    row_filters: Sequence[Filter],
) -> set[str] | None:
    """Stored values of table.column containing the literal's words, or None if unknown."""
    words = re.findall(r"[0-9a-z]+", value.lower())
    if not words:
        return None
    col = exp.column(column, table=table, quoted=True)
    query = (
        exp.select(col)
        .from_(exp.table_(table, quoted=True))
        .where(exp.Like(this=exp.Lower(this=col.copy()), expression=exp.Literal.string(f"%{'%'.join(words)}%")))
        .group_by(col.copy())  # not DISTINCT: Postgres requires ORDER BY items in a DISTINCT list
        .order_by(exp.Length(this=col.copy()))  # exact and near-exact values first
        .limit(_MAX_CANDIDATES)
    )
    try:
        compiled = validate_sql(query.sql(dialect=catalog.sql_dialect), catalog, row_filters=row_filters).compiled
        rows = probe(compiled)
    except Exception:  # noqa: BLE001 — a failed lookup leaves the literal as written
        return None
    return {r[0] for r in rows if isinstance(r[0], str)}
