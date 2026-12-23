"""Validate model-written SQL against the approved catalog (the SQL planner path).

The model's SQL is never executed as written. It is parsed into an AST,
every column is resolved against the catalog schema (sqlglot `qualify`), and
the resolved tree must satisfy an **allowlist** policy:

  - exactly one read-only query (SELECT / UNION / INTERSECT / EXCEPT, CTEs allowed)
  - sources are catalog tables or CTEs/derived tables; no table functions
  - every projected/filtered/ordered expression resolves to an approved catalog
    column (or a pure function of those); no COLUMNS(), #n, STRUCT(*), whole-row
  - every join is on an approved join key, or on one column compared with itself where one
    side has a single row for it (a total beside its rows)
  - the owner's rules hold: levels, the end of the data, metric formulas (`kernel/rules.py`)
  - only known SQL functions; no session/meta helpers (CURRENT_USER, VERSION, …)
  - no total counts a row twice, through any subquery or CTE (`kernel/grain.py`)
  - an outer LIMIT no larger than the catalog maximum (no LIMIT n PERCENT)

The SQL that runs is regenerated from the validated tree, never the model text.

Principal row filters are injected by replacing each filtered base table with a
filtered subquery, so no part of the query can see unfiltered rows.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from secure_query.kernel.catalog import Catalog
from secure_query.kernel.compile import CompiledQuery, compile_filter, exists_through
from secure_query.kernel.errors import ValidationError
from secure_query.kernel.errors import sql_error as _error
from secure_query.kernel.grain import Facts, join_errors, read_by, repeated_rows
from secure_query.kernel.joins import approved_path
from secure_query.kernel.logical_plan import Filter
from secure_query.kernel.rules import clock_errors, fill_metrics, level_errors

_STATEMENTS = tuple(
    getattr(exp, name)
    for name in (
        "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Command",
        "Copy", "Pragma", "Set", "Use", "Transaction", "Commit", "Rollback", "LoadData",
        "Attach", "Detach", "Install", "Grant", "Revoke", "Cache", "Uncache", "Refresh",
        "Analyze", "Export", "Describe", "Summarize",
    )
    if hasattr(exp, name)
)
# Nodes that read columns without becoming Column refs — allowlist rejects them.
_FORBIDDEN_SHAPES = tuple(
    getattr(exp, name)
    for name in (
        "Columns",  # DuckDB COLUMNS('Email') / COLUMNS(*)
        "PositionalColumn",  # #12
        "Struct",  # STRUCT(*) / struct(c.*) packs every column including PII
        "TableSample",
        "Version",  # VERSION AS OF — time-travel / alternate snapshot
        "HistoricalData",  # DuckDB AT (VERSION => n): reads rows deleted since, e.g. for privacy
        # Who and where the query runs (CURRENT_DATE and the clock are allowed: they read no
        # data and "how old" / "this year" need them; the answer then depends on the day).
        "CurrentUser",
        "CurrentSchema",
        "CurrentCatalog",
        "CurrentDatabase",
        "CurrentVersion",
        "SessionParameter",
        "Lock",  # FOR UPDATE / FOR SHARE — not a read-only snapshot
        "Explode",  # one row becomes several: a table function in the SELECT or in LATERAL VIEW
        "Inline",
        "Stack",
        "Unnest",
        "TableColumn",  # Postgres whole-row `SELECT c FROM t c`
    )
    if hasattr(exp, name)
)
# Functions sqlglot does not model as typed nodes, per dialect (only those that exist
# there). Any other unknown function, or any dialect not listed, is rejected.
_SAFE_ANONYMOUS = {
    "duckdb": frozenset({"strftime", "strptime", "date_part", "datediff", "date_diff"}),
    "postgres": frozenset({"date_part"}),
    "databricks": frozenset(),
}


# Functions that build values or rows from a number: one call can allocate gigabytes
# (repeat('x', 2e9), generate_series(1, 2e9)), and a statement timeout does not bound memory.
_UNBOUNDED_FUNCTIONS = tuple(
    getattr(exp, name)
    for name in ("Repeat", "Pad", "GenerateSeries", "ExplodingGenerateSeries", "GenerateDateArray")
    if hasattr(exp, name)
)


@dataclass(frozen=True)
class ValidatedSql:
    """A policy-checked query plus what it reads, for semantic guards and audit."""

    compiled: CompiledQuery
    columns: frozenset[tuple[str, str]]
    """(table, column) for every catalog column the query reads, canonical names."""
    tables: frozenset[str]
    filter_strings: tuple[str, ...]
    """String literals in WHERE / HAVING / ON (values the query filters on)."""
    filter_numbers: tuple[float, ...]
    aggregates: frozenset[str]
    """Lower-case aggregate names used (count, sum, avg, min, max)."""
    limit: int | None = None
    """Outer LIMIT value after enforcement (None = no LIMIT in original SQL)."""


class SqlValidationFailed(Exception):
    def __init__(self, errors: list[ValidationError]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"{e.code}: {e.message}" for e in errors))


def validate_sql(
    sql: str, catalog: Catalog, *, row_filters: Sequence[Filter] = ()
) -> ValidatedSql:
    """Return the policy-checked query (with row filters applied) or raise SqlValidationFailed."""
    dialect = catalog.sql_dialect  # the model is prompted for this dialect, too
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except SqlglotError as exc:  # ParseError, TokenError, …
        raise SqlValidationFailed([_error("sql.parse", str(exc).splitlines()[0])]) from exc
    if len(statements) != 1:
        raise SqlValidationFailed([_error("sql.statements", "exactly one statement is allowed")])
    tree = statements[0]
    if not isinstance(tree, exp.Query) or any(isinstance(n, _STATEMENTS) for n in tree.walk()):
        raise SqlValidationFailed([_error("sql.read_only", "only a read-only SELECT is allowed")])
    if any(w.args.get("recursive") for w in tree.find_all(exp.With)):
        raise SqlValidationFailed([_error("sql.recursive", "recursive CTEs are not allowed (unbounded)")])
    unbounded = sorted({type(f).__name__ for f in tree.find_all(*_UNBOUNDED_FUNCTIONS)})
    if unbounded:
        raise SqlValidationFailed(
            [_error("sql.function", f"{', '.join(unbounded)} can allocate unbounded memory; not allowed")]
        )
    errors = clock_errors(tree, catalog)
    if broken := fill_metrics(tree, catalog):
        raise SqlValidationFailed([*errors, *broken])
    for fetch in list(tree.find_all(exp.Fetch)):
        # FETCH FIRST 3 ROWS ONLY is LIMIT 3, which is what every check below reads. WITH TIES and
        # PERCENT ask for something LIMIT does not say, and _forbid_shapes refuses them.
        options = fetch.args.get("limit_options")
        if options is None or not (options.args.get("with_ties") or options.args.get("percent")):
            fetch.replace(exp.Limit(expression=fetch.args.get("count") or exp.Literal.number(1)))
    shape_errors = _forbid_shapes(tree)
    if shape_errors:
        raise SqlValidationFailed(shape_errors)
    misquoted = _misquoted_identifiers(tree, catalog, dialect)
    if misquoted:
        raise SqlValidationFailed(
            [
                _error(
                    "sql.quoted_identifier",
                    f"{', '.join(misquoted)} is a string literal in {dialect} SQL, not a column; "
                    "quote identifiers with backticks",
                )
            ]
        )

    tables = {t.name.lower(): t for t in catalog.tables}
    schema = {t.name: {c.name: c.dtype for c in t.columns} for t in catalog.tables}
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            raise SqlValidationFailed([_error("sql.table_function", "table functions are not allowed")])
        if not table.args.get("catalog") and table.text("db").lower() == catalog.tenant_id.lower():
            # The catalog summary the model reads names its tenant, and on Databricks the model
            # often writes it as the schema. Only that qualifier is dropped, so the configured
            # schema and every check below still apply; any other is refused.
            table.set("db", None)
        if table.args.get("db") or table.args.get("catalog"):
            raise SqlValidationFailed([_error("sql.unknown_table", f"{table.sql()} is not a catalog table")])
        if table.name.lower() not in tables and table.name.lower() not in ctes:
            raise SqlValidationFailed([_error("sql.unknown_table", f"{table.name} is not in the catalog")])
        if table.args.get("version") is not None or table.args.get("sample") is not None:
            raise SqlValidationFailed(
                [_error("sql.forbidden", "VERSION AS OF / TABLESAMPLE are not allowed")]
            )

    _name_outputs(tree, catalog)
    try:
        tree = qualify(
            tree, schema=schema, dialect=dialect, validate_qualify_columns=True, identify=True
        )
    except (OptimizeError, SqlglotError) as exc:
        raise SqlValidationFailed([*errors, _error("sql.unknown_column", str(exc).splitlines()[0])]) from exc

    _restore_case(tree, tables)
    used: set[tuple[str, str]] = set()
    for func in tree.find_all(exp.Anonymous):
        if str(func.this).lower() not in _SAFE_ANONYMOUS.get(dialect, frozenset()):
            errors.append(_error("sql.function", f"function {func.this} is not allowed"))
    # Qualify rewrites Postgres `SELECT c FROM t c` into TableColumn; catch it here.
    table_column = getattr(exp, "TableColumn", None)
    if table_column is not None and any(isinstance(n, table_column) for n in tree.walk()):
        errors.append(
            _error(
                "sql.whole_row",
                "whole-row table references are not allowed; name the columns",
            )
        )
    # scope.columns omits `c.*` under CAST/COUNT; walk the tree for starred columns.
    for column in tree.find_all(exp.Column):
        if isinstance(column.this, exp.Star):
            errors.append(
                _error(
                    "sql.star",
                    "qualified star / whole-row references are not allowed; name the columns",
                )
            )
            break
    # Unqualified column whose name is an alias of its own or an outer query = whole-row reference.
    aliases = {id(s.expression): {a.lower() for a in s.sources} for s in traverse_scope(tree)}
    for column in tree.find_all(exp.Column):
        around, query = set(), column.find_ancestor(exp.Query)
        while isinstance(query, exp.Query) and not column.table:
            around |= aliases.get(id(query), set())
            query = query.find_ancestor(exp.Query, exp.CTE)  # a CTE does not see the query it serves
        if column.name.lower() in around:
            errors.append(
                _error(
                    "sql.whole_row",
                    f"{column.name} names a table alias, not a column; name the columns",
                )
            )
            break

    for scope in traverse_scope(tree):
        base = {
            alias: tables[src.name.lower()]
            for alias, src in scope.sources.items()
            if isinstance(src, exp.Table) and src.name.lower() in tables
        }
        derived_aliases = {
            alias for alias, src in scope.sources.items() if alias not in base
        }
        source_aliases = {a.lower() for a in scope.sources}
        for column in scope.columns:
            if isinstance(column.this, exp.Star):
                continue  # already reported above
            # Whole-row leftovers: alias names a source, not a column.
            if not column.table and column.name.lower() in source_aliases:
                errors.append(
                    _error(
                        "sql.whole_row",
                        f"{column.name} names a table alias, not a column; name the columns",
                    )
                )
                continue
            spec_table = base.get(column.table)
            if (
                spec_table is None
                and column.table
                and column.table not in derived_aliases
                and column.table.lower() not in source_aliases
            ):
                # Correlated reference: the column belongs to a source of an enclosing
                # query. It gets the same catalog and PII checks as a local column.
                outer = scope.parent
                while outer is not None and column.table not in outer.sources:
                    outer = outer.parent
                if outer is None:
                    errors.append(_error("sql.unknown_column", column.sql()))
                    continue
                source = outer.sources[column.table]
                if isinstance(source, exp.Table) and source.name.lower() in tables:
                    spec_table = tables[source.name.lower()]
            if spec_table is None:
                continue  # CTE / derived output: validated in its own scope
            cols = {c.name.lower(): c for c in spec_table.columns}
            spec = cols.get(column.name.lower())
            if spec is None:
                errors.append(_error("sql.unknown_column", f"{spec_table.name}.{column.name}"))
            elif spec.pii_risk == "high":
                errors.append(
                    _error("sql.pii", f"{spec_table.name}.{spec.name} is restricted (pii=high)")
                )
            else:
                used.add((spec_table.name, spec.name))
        if isinstance(scope.expression, exp.Select):
            facts = Facts(scope, catalog)
            joins = join_errors(facts)
            errors.extend(joins)
            errors.extend(_check_unused_joins(facts))
            if not any(e.code == "sql.join_cast" for e in joins):  # compared as text, nothing may repeat
                errors.extend(repeated_rows(facts))
            errors.extend(level_errors(facts))
    if errors:
        raise SqlValidationFailed(errors)

    strings, numbers = _filter_literals(tree)
    aggregates = frozenset(
        type(a).__name__.lower() for a in tree.find_all(exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
    )
    read_tables = frozenset(
        tables[t.name.lower()].name for t in tree.find_all(exp.Table) if t.name.lower() in tables
    )
    _inject_row_filters(tree, tables, row_filters, catalog)
    original_limit = _limit_value(tree)
    if original_limit is not None:
        _break_ties(tree)
    row_cap = _enforce_limit(tree, catalog)
    # Comments are inert in one statement, but model-written text then never reaches the
    # warehouse's query history or the evidence record.
    out = tree.sql(dialect=catalog.sql_dialect, comments=False)
    digest = hashlib.sha256(out.encode()).hexdigest()
    return ValidatedSql(
        compiled=CompiledQuery(
            sql=out, plan_hash=f"sql:{digest[:16]}", sql_hash=digest, parameters=[], row_cap=row_cap
        ),
        columns=frozenset(used),
        tables=read_tables,
        filter_strings=strings,
        filter_numbers=numbers,
        aggregates=aggregates,
        limit=original_limit,
    )


def _forbid_shapes(tree: exp.Expression) -> list[ValidationError]:
    """Reject AST shapes that read columns without becoming allowlisted Column refs."""
    errors: list[ValidationError] = []
    if _FORBIDDEN_SHAPES:
        found = sorted({type(n).__name__ for n in tree.find_all(*_FORBIDDEN_SHAPES)})
        if found:
            errors.append(
                _error(
                    "sql.forbidden",
                    f"{', '.join(found)} is not allowed; name approved catalog columns only",
                )
            )
    for limit in tree.find_all(exp.Limit, exp.Fetch):
        # LIMIT 100 PERCENT / LIMIT (SELECT …) bypass the integer row cap.
        node = limit.expression if isinstance(limit, exp.Limit) else limit
        options = limit.args.get("limit_options")
        percent = bool(getattr(options, "args", {}).get("percent")) if options is not None else False
        if percent or not (isinstance(node, exp.Literal) and node.is_int):
            errors.append(
                _error(
                    "sql.limit",
                    "LIMIT must be a fixed integer (PERCENT / WITH TIES / expressions are not allowed)",
                )
            )
            break
    return errors


def _misquoted_identifiers(tree: exp.Expression, catalog: Catalog, dialect: str) -> list[str]:
    """String literals that spell a catalog column, in dialects where "x" is a string.

    In Databricks/Spark SQL `SELECT "Name" FROM Genre WHERE "Name" = 'Rock'` is valid and
    returns the text 'Name' on every row with a filter that is never true: a silent wrong
    answer. Such a literal is almost always an identifier quoted the wrong way.
    """
    if '"' not in sqlglot.Dialect.get_or_raise(dialect).tokenizer_class.QUOTES:
        return []
    columns = {c.name.lower() for t in catalog.tables for c in t.columns}
    return sorted(
        {f'"{lit.this}"' for lit in tree.find_all(exp.Literal) if lit.is_string and lit.this.lower() in columns}
    )


def _restore_case(tree: exp.Expression, tables: dict) -> None:
    """qualify lower-cases identifiers; put back catalog spelling (case-sensitive backends)."""
    columns = {
        c.name.lower(): c.name for t in tables.values() for c in t.columns
    }
    for table in tree.find_all(exp.Table):
        spec = tables.get(table.name.lower())
        if spec is not None:
            table.set("this", exp.to_identifier(spec.name, quoted=True))
    for column in tree.find_all(exp.Column):
        canonical = columns.get(column.name.lower())
        if canonical is not None:
            column.set("this", exp.to_identifier(canonical, quoted=True))


def _filter_literals(tree: exp.Expression) -> tuple[tuple[str, ...], tuple[float, ...]]:
    strings: list[str] = []
    numbers: list[float] = []
    for clause in tree.find_all(exp.Where, exp.Having, exp.Join):
        for lit in clause.find_all(exp.Literal):
            if lit.is_string:
                strings.append(lit.this)
            elif lit.is_number:
                numbers.append(float(lit.this))
    return tuple(strings), tuple(numbers)


def _inject_row_filters(
    tree: exp.Expression, tables: dict, row_filters: Sequence[Filter], catalog: Catalog
) -> None:
    """Restrict every base table the query reads to rows the principal may see.

    A filtered table X becomes (SELECT * FROM X WHERE <filters>). Any other
    table T is restricted through its approved join path to X with an EXISTS
    semi-join (no row duplication in either direction), the same rows the
    LogicalPlan path reaches by auto-joining X. A table with no approved path
    to X cannot be filtered and is rejected.
    """
    by_table: dict[str, list[Filter]] = {}
    for filt in row_filters:
        canonical = tables[filt.column.table_id.lower()].name
        by_table.setdefault(canonical, []).append(filt)
    if not by_table:
        return
    errors: list[ValidationError] = []
    for table in list(tree.find_all(exp.Table)):
        spec = tables.get(table.name.lower())
        if spec is None:
            continue  # CTE reference: its body is rewritten through its own tables
        outer = "_rf_row"
        inner = exp.select("*").from_(
            exp.Table(this=exp.to_identifier(spec.name, quoted=True), alias=exp.TableAlias(this=exp.to_identifier(outer, quoted=True)))
        )
        for target, filters in by_table.items():
            if target == spec.name:
                for filt in filters:
                    inner = inner.where(_requalify(compile_filter(filt), spec.name, outer))
                continue
            try:
                path = approved_path(catalog, spec.name, target)
            except ValueError as exc:
                errors.append(_error("sql.row_filter_ambiguous", str(exc)))
                continue
            if path is None:
                errors.append(
                    _error(
                        "sql.row_filter_unreachable",
                        f"{spec.name} has no approved join path to {target}, so the "
                        "principal's row filter cannot be applied",
                    )
                )
                continue
            inner = inner.where(exists_through(path, filters, outer))
        alias = table.alias or spec.name
        table.replace(
            exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias, quoted=True)))
        )
    if errors:
        raise SqlValidationFailed(errors)


def _name_outputs(tree: exp.Query, catalog: Catalog) -> None:
    """Give each computed column the query left unnamed a heading a person can read.

    The parser's stand-in would be `_col_0`. The name says what the column computes (`count`,
    `avg_age`) and is one nothing in the query or the catalog uses, so no reference in the
    query can change meaning.
    """
    first = tree
    while isinstance(first, (exp.SetOperation, exp.Subquery)):
        first = first.this  # a UNION takes its headings from its first SELECT
    taken = {i.name.lower() for i in tree.find_all(exp.Identifier)}
    taken |= {c.name.lower() for t in catalog.tables for c in t.columns}
    for item in list(first.expressions):
        if item.output_name:  # a plain column, a star, or named by the query
            continue
        computed = item
        while isinstance(computed, (exp.Round, exp.Cast, exp.Paren)):
            computed = computed.this
        base = "result"  # a ratio or a CASE: no one word says what it is
        if isinstance(computed, exp.Func) and not isinstance(computed, (exp.Case, exp.If, exp.Anonymous)):
            columns = {c.name.lower() for c in computed.find_all(exp.Column)}
            base = "_".join([computed.key, *(columns if len(columns) == 1 else ())])
        name, n = base, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        taken.add(name)
        item.replace(exp.alias_(item.copy(), name, quoted=True))


def _requalify(node: exp.Expression, table: str, alias: str) -> exp.Expression:
    for col in node.find_all(exp.Column):
        if col.table == table:
            col.set("table", exp.to_identifier(alias, quoted=True))
    return node


def _as_set(select: exp.Select) -> bool:
    """The rows of `select` are only used as a set: under IN / EXISTS, or a branch of a
    set operation that removes duplicates. Repeated rows cannot change the answer there."""
    parent = select.parent
    while isinstance(parent, (exp.Subquery, exp.Paren)):
        parent = parent.parent
    if isinstance(parent, (exp.In, exp.Exists, exp.Intersect, exp.Except)):
        return True
    return isinstance(parent, exp.Union) and bool(parent.args.get("distinct"))


def _check_unused_joins(facts: Facts) -> list[ValidationError]:
    """A joined table none of whose columns are used repeats or drops rows silently.

    Allowed when the query deduplicates or aggregates (DISTINCT, GROUP BY, aggregates)
    or its rows are used as a set (`_as_set`), where the join can only act as an existence
    filter. A table whose columns another join's ON uses is a bridge on the join path,
    not unused (a -> bridge -> c). A subquery with one row for each of ours is a filter the
    query wrote on purpose (each station's latest day, the top five).
    """
    scope, select = facts.scope, facts.scope.expression
    if not select.args.get("joins"):
        return []
    if select.args.get("distinct") or select.args.get("group") or select.find(exp.AggFunc) or _as_set(select):
        return []
    on_columns = {
        id(col) for join in select.args["joins"] for col in (join.args.get("on") or exp.null()).find_all(exp.Column)
    }
    used = {col.table for col in scope.columns if id(col) not in on_columns}
    for join in select.args["joins"]:  # bridges: named in the ON of a join other than their own
        own = join.this.alias_or_name
        used.update(c.table for c in (join.args.get("on") or exp.null()).find_all(exp.Column) if c.table != own)
    errors = []
    for join in select.args["joins"]:
        alias = join.this.alias_or_name
        others = [a for a, _ in read_by(scope) if a != alias]
        subquery = not isinstance(scope.sources.get(alias), exp.Table) and join.side not in ("RIGHT", "FULL")
        if alias not in used and not (subquery and facts.one_row_per(alias, others)):
            errors.append(
                _error(
                    "sql.unused_join",
                    f"{join.this.name} is joined but none of its columns are used, which "
                    f"repeats or drops rows. If it is a filter, keep the condition as a WHERE "
                    f"EXISTS subquery on {join.this.name}; remove the join only "
                    "if the question does not need it",
                )
            )
    return errors


def _limit_value(query: exp.Expression) -> int | None:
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


def _break_ties(tree: exp.Query) -> None:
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
    digest = hashlib.sha256(sql.encode()).hexdigest()
    rows = run(CompiledQuery(sql=sql, plan_hash=f"sql:{digest[:16]}", sql_hash=digest, parameters=[]))
    if len(rows) <= shown:
        return 0
    last = tuple(rows[shown - 1][-width:])
    tied = 0
    for row in rows[shown:]:
        if tuple(row[-width:]) != last:
            break
        tied += 1
    return tied


def _tie_check(compiled: CompiledQuery, dialect: str, shown: int) -> tuple[str, int] | None:
    """The tie check's SQL and how many sort values it adds, or None when there is nothing to check."""
    try:
        tree = sqlglot.parse_one(compiled.sql, read=dialect)
        order = tree.args.get("order")
        if not isinstance(tree, exp.Select) or order is None or tree.args.get("offset") or _limit_value(tree) != shown:
            return None
        terms, width = order.expressions, len(tree.expressions)
        if len(terms) > width and all(  # _break_ties ordered by every output column last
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
    digest = hashlib.sha256(sql.encode()).hexdigest()
    return CompiledQuery(sql=sql, plan_hash=f"sql:{digest[:16]}", sql_hash=digest, parameters=[])


def _enforce_limit(tree: exp.Query, catalog: Catalog) -> int | None:
    """Cap the outer LIMIT, and push it into the CTE/subquery a bare projection reads.

    `WITH i AS (SELECT * FROM Invoice) SELECT * FROM i LIMIT 10` would otherwise
    materialize every Invoice row on a warehouse that does not inline the CTE.
    Returns the cap when the kernel imposed it (the query asked for no limit or a larger one).
    """
    value = _limit_value(tree)
    if value is None and not catalog.require_limit:
        return None
    cap = min(value or catalog.max_limit, catalog.max_limit)
    imposed = value is None or value > catalog.max_limit
    if imposed:
        tree.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    source = _projected_source(tree)
    if source is not None:
        inner = _limit_value(source)
        if inner is None or inner > cap:
            source.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    return cap if imposed else None
