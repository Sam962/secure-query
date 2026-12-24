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
  - it is made only of the constructs and functions listed below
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
from sqlglot.helper import find_new_name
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

# What a query may be made of, by sqlglot's names. Whatever is on neither list is refused, so a
# construct nobody thought of, or one a later sqlglot learns to read, stays closed until it is added.
_SHAPES = frozenset(
    (
        "Select Union Intersect Except Subquery With CTE From Join Lateral Table TableAlias Where Group "
        "Having Qualify Order Ordered Limit LimitOptions Fetch Offset Distinct Rollup Cube GroupingSets "
        "Window WindowSpec Filter WithinGroup IgnoreNulls RespectNulls "
        "Alias Column Identifier Star Dot Bracket Paren Tuple Literal Boolean Null Interval IntervalSpan "
        "Var DataType DataTypeParam JSONPath JSONPathRoot JSONPathKey JSONPathSubscript "
        "Not EQ NEQ GT GTE LT LTE NullSafeEQ NullSafeNEQ Is In Between Like ILike SimilarTo Glob Escape "
        "Any All Add Sub Mul Div IntDiv Mod Neg DPipe BitwiseAnd BitwiseOr AtTimeZone FromTimeZone"
    ).split()
)
# Functions that make one value from their arguments, one row or one group at a time. Left out: what
# reads something else (SECRET, READ_CSV, CURRENT_USER) or every column (STRUCT, COLUMNS), sends values
# to a model (AI_CLASSIFY), makes rows (EXPLODE), can fill the memory from one number (REPEAT, SPACE)
# or answers differently each time (RANDOM, UUID). The clock is in: it reads no data, and "this year"
# needs it.
_FUNCTIONS = frozenset(
    (
        "And Or Xor Case If Coalesce Nullif Nvl2 Greatest Least EqualNull DecodeCase IsNan Exists "
        "Cast TryCast ToChar ToNumber ToDouble ToBoolean Collate "
        "Abs Ceil Floor Round Trunc Sign Sqrt Cbrt Pow Exp Ln Log Pi Radians Degrees Sin Cos Tan Asin "
        "Acos Atan Atan2 SafeDivide SafeAdd SafeSubtract SafeMultiply WidthBucket "
        "Lower Upper Initcap Trim Length Substring SubstringIndex Left Right Replace Translate Concat "
        "ConcatWs StrPosition Contains StartsWith EndsWith Reverse Split SplitPart StringToArray Ascii "
        "Chr RegexpLike RegexpILike RegexpFullMatch RegexpExtract RegexpExtractAll RegexpReplace "
        "RegexpCount RegexpInstr RegexpSubstr RegexpSplit Levenshtein Soundex ParseUrl "
        "CurrentDate CurrentTimestamp CurrentDatetime CurrentTime Localtimestamp Date Time Timestamp "
        "Datetime DateAdd DateSub DateDiff DateTrunc DateBin TimestampAdd TimestampSub TimestampDiff "
        "TimestampTrunc DatetimeAdd DatetimeSub DatetimeDiff DatetimeTrunc TimeAdd TimeSub TimeDiff "
        "TimeTrunc AddMonths MonthsBetween LastDay NextDay Extract Year Quarter Month Week WeekOfYear Day "
        "DayOfMonth DayOfWeek DayOfWeekIso DayOfYear Dayname Monthname Hour Minute Second YearOfWeek "
        "YearOfWeekIso DateFromParts TimestampFromParts TimeFromParts MakeInterval DateFromUnixDate "
        "UnixDate UnixToTime UnixToStr UnixSeconds UnixMillis UnixMicros TimeToUnix StrToDate StrToTime "
        "StrToUnix TimeToStr TimeStrToTime TimeStrToDate DateStrToDate TsOrDsToDate TsOrDsToDateStr "
        "TsOrDsToTimestamp TsOrDsToDatetime TsOrDsToTime TsOrDsAdd TsOrDsDiff ParseDatetime ParseTime "
        "ConvertTimezone "
        "Count CountIf Sum Avg Min Max AnyValue First Last ArgMax ArgMin Median Mode PercentileCont "
        "PercentileDisc Quantile ApproxQuantile ApproxDistinct Stddev StddevPop StddevSamp Variance "
        "VariancePop Corr CovarPop CovarSamp Skewness Kurtosis RegrSlope RegrIntercept RegrR2 LogicalAnd "
        "LogicalOr GroupConcat ArrayAgg ArrayUniqueAgg Grouping GroupingId "
        "RowNumber Rank DenseRank PercentRank CumeDist Ntile Lag Lead FirstValue LastValue NthValue "
        "Array ArrayContains ArraySize ArrayToString ArraySort ArrayDistinct ArrayMin ArrayMax ArrayFirst "
        "ArrayLast JSONExtract JSONExtractScalar JSONBExtract JSONBExtractScalar"
    ).split()
)
# Functions sqlglot does not know as nodes of their own, per dialect (only those that exist there).
_SAFE_ANONYMOUS = {
    "duckdb": frozenset({"strftime", "strptime", "date_part", "datediff", "date_diff"}),
    "postgres": frozenset({"date_part"}),
    "databricks": frozenset({"make_date", "date_part", "weekday", "try_to_date", "try_to_timestamp"}),
}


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
    if not isinstance(tree, exp.Query):
        raise SqlValidationFailed([_error("sql.read_only", "only a read-only SELECT is allowed")])
    if any(w.args.get("recursive") for w in tree.find_all(exp.With)):
        wrong = "recursive CTEs are not allowed (unbounded): join the table to itself once for each level"
        raise SqlValidationFailed([_error("sql.recursive", wrong)])
    errors = clock_errors(tree, catalog)
    if broken := fill_metrics(tree, catalog) or _not_listed(tree, dialect):
        raise SqlValidationFailed([*errors, *broken])
    for fetch in list(tree.find_all(exp.Fetch)):
        # FETCH FIRST 3 ROWS ONLY is LIMIT 3, which is what every check below reads. WITH TIES and
        # PERCENT ask for something LIMIT does not say, and _limit_errors refuses them.
        options = fetch.args.get("limit_options")
        if options is None or not (options.args.get("with_ties") or options.args.get("percent")):
            fetch.replace(exp.Limit(expression=fetch.args.get("count") or exp.Literal.number(1)))
    if limit_errors := _limit_errors(tree):
        raise SqlValidationFailed(limit_errors)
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
        # The catalog summary the model reads names its tenant, and on Databricks the model often
        # writes it as the schema. Only that qualifier is accepted, and _own_names drops it, so
        # the configured schema and every check below still apply; any other is refused.
        if table.args.get("catalog") or table.db.lower() not in ("", catalog.tenant_id.lower()):
            raise SqlValidationFailed([_error("sql.unknown_table", f"{table.sql()} is not a catalog table")])
        if table.name.lower() not in tables and table.name.lower() not in ctes:
            raise SqlValidationFailed([_error("sql.unknown_table", f"{table.name} is not in the catalog")])

    _name_outputs(tree, catalog)
    try:
        tree = qualify(
            tree, schema=schema, dialect=dialect, validate_qualify_columns=True, identify=True
        )
    except (OptimizeError, SqlglotError) as exc:
        raise SqlValidationFailed([*errors, _error("sql.unknown_column", str(exc).splitlines()[0])]) from exc

    _own_names(tree, tables)
    _restore_case(tree, tables)
    used: set[tuple[str, str]] = set()
    # Qualify rewrites Postgres `SELECT c FROM t c` into TableColumn; catch it here.
    table_column = getattr(exp, "TableColumn", None)
    if table_column is not None and any(isinstance(n, table_column) for n in tree.walk()):
        errors.append(
            _error(
                "sql.whole_row",
                "whole-row table references are not allowed; name the columns",
            )
        )
    # qualify has written out every `SELECT *`. A star that is left stands for columns nobody checked
    # (`CAST(c.* AS TEXT)`; DuckDB's `* LIKE '%mail%'` shows the columns so named), except in COUNT(*).
    if any(not isinstance(star.parent, exp.Count) for star in tree.find_all(exp.Star)):
        wrong = "qualified star / whole-row references are not allowed; name the columns"
        errors.append(_error("sql.star", wrong))
    # A column still without a table is an output the query sorts by, or it is refused: named like a
    # source in reach it is that source's whole row, else the catalog has no such column, which
    # qualify does not report in HAVING.
    aliases = {id(s.expression): {name.lower() for name, _ in s.references} for s in traverse_scope(tree)}
    for column in tree.find_all(exp.Column):
        sorts = _sorts_by_output(column)
        if column.table or sorts and isinstance(column.parent, exp.Ordered):
            continue
        around, query = set(), column.find_ancestor(exp.Query)
        while isinstance(query, exp.Query):
            around |= aliases.get(id(query), set())
            query = query.find_ancestor(exp.Query, exp.CTE)  # a CTE does not see the query it serves
        if column.name.lower() in around:
            wrong = f"{column.name} names a table alias, not a column; name the columns"
            errors.append(_error("sql.whole_row", wrong))
            break
        if not sorts:
            errors.append(_error("sql.unknown_column", column.name))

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
            errors.extend(_compares_with_itself(scope))
    if errors:
        raise SqlValidationFailed(errors)

    strings, numbers = _filter_literals(tree)
    aggregates = frozenset(
        type(a).__name__.lower() for a in tree.find_all(exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
    )
    read_tables = frozenset(
        tables[t.name.lower()].name for t in tree.find_all(exp.Table) if t.name.lower() in tables
    )
    tree = _without_qualify(tree, catalog.sql_dialect)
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


def _compares_with_itself(scope) -> list[ValidationError]:
    """`id IN (SELECT id FROM t)` where t has no id takes the id of the query around it, so it holds
    for every row or for none. SQL allows it and nobody means it."""
    select, own = scope.expression, {alias for alias, _ in scope.references}
    test = select.parent.parent if isinstance(select.parent, exp.Subquery) else select.parent
    returned = [column for output in select.expressions for column in output.find_all(exp.Column)]
    if not isinstance(test, exp.In) or not own or not returned or any(c.table in own for c in returned):
        return []
    wrong = f"IN compares the outer query's {returned[0].name} with itself; return a column of {', '.join(sorted(own))}"
    return [_error("sql.unknown_column", wrong)]


def _sorts_by_output(column: exp.Column) -> bool:
    """Whether the column is in the ORDER BY or DISTINCT ON of a query with an output of that name.
    `ORDER BY total` sorts by the output `total` on every engine, also when a table in the FROM is
    called `total`."""
    clause = column.find_ancestor(exp.Order, exp.Distinct, exp.Query)
    query = clause.parent if isinstance(clause, (exp.Order, exp.Distinct)) else None
    return isinstance(query, exp.Query) and column.name in query.named_selects


def _not_listed(tree: exp.Expression, dialect: str) -> list[ValidationError]:
    """What the query is made of and neither list above holds."""
    known, functions, shapes = _SAFE_ANONYMOUS.get(dialect, frozenset()), set(), set()
    for node in tree.walk():
        if isinstance(node, exp.Anonymous):  # `other.strftime(x)` is whatever somebody put in `other`
            if str(node.this).lower() not in known or isinstance(node.parent, exp.Dot):
                functions.add(str(node.this))
        elif isinstance(node, exp.Func):
            if type(node).__name__ not in _FUNCTIONS:
                functions.add(node.sql_name())
        elif type(node).__name__ not in _SHAPES:
            shapes.add(type(node).__name__)
    wrong = "is not allowed; name approved catalog columns only"
    return [_error("sql.function", f"function {name} is not allowed") for name in sorted(functions)] + [
        _error("sql.forbidden", f"{name} {wrong}") for name in sorted(shapes)
    ]


def _limit_errors(tree: exp.Expression) -> list[ValidationError]:
    errors: list[ValidationError] = []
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


def with_references(tree: exp.Expression) -> set[int]:
    """The ids of the table nodes that name a WITH query they can see. Every other one is a table,
    also when it has such a name: `WITH payroll AS (SELECT * FROM payroll)` reads the table payroll."""
    return {id(t) for s in traverse_scope(tree) for t in s.tables if not t.db and t.name in s.cte_sources}


def _own_names(tree: exp.Expression, tables: dict) -> None:
    """Refuse a table outside the catalog, whatever names the query gives its WITH queries. One named
    like a catalog table gets another name, so that no later step takes one for the other."""
    seen = with_references(tree)
    ctes = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
    new = {name: find_new_name(ctes | set(tables), name) for name in ctes & set(tables)}
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        if id(table) in seen:
            table.set("this", exp.to_identifier(new.get(name, table.name), quoted=True))
        elif name not in tables:
            raise SqlValidationFailed([_error("sql.unknown_table", f"{table.name} is not in the catalog")])
        table.set("db", None)
    for cte in tree.find_all(exp.CTE):
        cte.args["alias"].set("this", exp.to_identifier(new.get(cte.alias.lower(), cte.alias), quoted=True))


def _restore_case(tree: exp.Expression, tables: dict) -> None:
    """qualify lower-cases identifiers; put back catalog spelling (case-sensitive backends).

    Only on catalog tables and their columns: what a subquery returns keeps the lower case.
    """
    for scope in traverse_scope(tree):
        read = {name: t for name, t in scope.sources.items() if isinstance(t, exp.Table) and t.name.lower() in tables}
        for column in scope.columns:
            for spec in tables[read[column.table].name.lower()].columns if column.table in read else ():
                if spec.name.lower() == column.name.lower():
                    column.set("this", exp.to_identifier(spec.name, quoted=True))
        for table in read.values():
            table.set("this", exp.to_identifier(tables[table.name.lower()].name, quoted=True))


def _without_qualify(tree: exp.Query, dialect: str) -> exp.Query:
    """`QUALIFY c` as a subquery that computes `c`, with the filter, the sort and the limit around it.

    Postgres has no QUALIFY and Databricks takes no total in one. sqlglot's own rewrite for Postgres
    leaves the LIMIT inside, where it cuts rows before the filter sees them.
    """
    for select in reversed(list(tree.find_all(exp.Select))):  # the innermost first
        grouped = dialect == "databricks" and select.args.get("group")
        if select.args.get("qualify") and (dialect == "postgres" or grouped):
            outer = _filter_outside(select.copy())
            tree = outer if select is tree else tree
            select.replace(outer)
    return tree


def _filter_outside(select: exp.Select) -> exp.Select:
    outer = exp.select(*(exp.column(name, quoted=True) for name in select.named_selects))
    for part in ("distinct", "order", "limit", "offset"):
        if select.args.get(part):
            outer.set(part, select.args[part].pop())

    def inside(node: exp.Expression, name: str) -> exp.Column:
        """The outer query's name for `node`, which the subquery computes beside its outputs."""
        name = find_new_name(select.named_selects, name)
        select.select(exp.alias_(node, name, quoted=True), copy=False)
        return exp.column(name, quoted=True)

    for term in outer.args["order"].expressions if outer.args.get("order") else ():
        if any(c.table for c in term.find_all(exp.Column)) or term.find(exp.AggFunc):
            term.set("this", inside(term.this.copy(), "sorted_by"))
    kept = inside(select.args["qualify"].pop().this, "kept")
    return outer.from_(select.subquery("ranked")).where(kept)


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
