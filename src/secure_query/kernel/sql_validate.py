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

from collections.abc import Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.helper import find_new_name
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from secure_query.kernel.catalog import Catalog, TableSpec
from secure_query.kernel.errors import SqlValidationFailed, ValidationError
from secure_query.kernel.errors import sql_error as _error
from secure_query.kernel.filters import Filter
from secure_query.kernel.grain import Facts, join_errors, read_by, repeated_rows
from secure_query.kernel.limits import break_ties, enforce_limit, limit_errors, limit_value
from secure_query.kernel.metrics import MetricSpec, metric_query
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.row_filters import inject_row_filters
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


def validate_sql(sql: str, catalog: Catalog, *, row_filters: Sequence[Filter] = ()) -> ValidatedSql:
    """Return the policy-checked query (with row filters applied) or raise SqlValidationFailed.

    Three steps: the text is one listed SELECT over catalog tables, every column resolves to one
    the caller may read, and each SELECT means what it says (joins, totals, the owner's rules).
    Only then is SQL written again from the tree.
    """
    dialect = catalog.sql_dialect  # the model is prompted for this dialect, too
    tables = {t.name.lower(): t for t in catalog.tables}
    tree = _parsed(sql, dialect)
    errors = clock_errors(tree, catalog)
    if broken := fill_metrics(tree, catalog) or _not_listed(tree, dialect):
        raise SqlValidationFailed([*errors, *broken])
    _check_written(tree, catalog, tables)
    tree = _resolved(tree, catalog, tables, errors)
    errors += _star_errors(tree) + _loose_columns(tree)
    used: set[tuple[str, str]] = set()
    for scope in traverse_scope(tree):
        errors += _column_errors(scope, tables, used)
        if isinstance(scope.expression, exp.Select):
            errors += _meaning_errors(scope, catalog)
    if errors:
        raise SqlValidationFailed(errors)
    return _written_again(tree, catalog, tables, row_filters, frozenset(used))


def _parsed(sql: str, dialect: str) -> exp.Query:
    """The text as one read-only query."""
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
    return tree


def _check_written(tree: exp.Query, catalog: Catalog, tables: dict[str, TableSpec]) -> None:
    """What can be told before columns are resolved: limits, quoting and the tables named."""
    for fetch in list(tree.find_all(exp.Fetch)):
        # FETCH FIRST 3 ROWS ONLY is LIMIT 3, which is what every check below reads. WITH TIES and
        # PERCENT ask for something LIMIT does not say, and _limit_errors refuses them.
        options = fetch.args.get("limit_options")
        if options is None or not (options.args.get("with_ties") or options.args.get("percent")):
            fetch.replace(exp.Limit(expression=fetch.args.get("count") or exp.Literal.number(1)))
    if wrong := limit_errors(tree):
        raise SqlValidationFailed(wrong)
    dialect = catalog.sql_dialect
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


def _resolved(
    tree: exp.Query, catalog: Catalog, tables: dict[str, TableSpec], errors: list[ValidationError]
) -> exp.Query:
    """Every column with its table and in the catalog's spelling, every star written out."""
    schema = {t.name: {c.name: c.dtype for c in t.columns} for t in catalog.tables}
    dialect = catalog.sql_dialect
    _name_outputs(tree, catalog)
    try:
        tree = qualify(
            tree, schema=schema, dialect=dialect, validate_qualify_columns=True, identify=True
        )
    except (OptimizeError, SqlglotError) as exc:
        raise SqlValidationFailed([*errors, _error("sql.unknown_column", str(exc).splitlines()[0])]) from exc

    _own_names(tree, tables)
    _restore_case(tree, tables)
    return tree


def _star_errors(tree: exp.Query) -> list[ValidationError]:
    """Whole rows and stars that stand for columns nobody checked."""
    errors = []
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
    return errors


def _loose_columns(tree: exp.Query) -> list[ValidationError]:
    """Columns that resolved to no table."""
    errors = []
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
    return errors


def _column_errors(
    scope: Scope, tables: dict[str, TableSpec], used: set[tuple[str, str]]
) -> list[ValidationError]:
    """Columns of one SELECT the caller may not read; those they may are added to `used`."""
    errors: list[ValidationError] = []
    for column in scope.columns:
        if isinstance(column.this, exp.Star):
            continue  # _star_errors
        where = scope
        if column.table and column.table.lower() not in {name.lower() for name in scope.sources}:
            # Correlated reference: the column belongs to a source of an enclosing query. It gets
            # the same catalog and PII checks as a local column.
            around = scope.parent
            while around is not None and column.table not in around.sources:
                around = around.parent
            if around is None:
                errors.append(_error("sql.unknown_column", column.sql()))
                continue
            where = around
        source = where.sources.get(column.table)
        table = tables.get(source.name.lower()) if isinstance(source, exp.Table) else None
        if table is None:
            continue  # CTE / derived output: validated in its own scope
        spec = next((c for c in table.columns if c.name.lower() == column.name.lower()), None)
        if spec is None:
            errors.append(_error("sql.unknown_column", f"{table.name}.{column.name}"))
        elif spec.pii_risk == "high":
            errors.append(_error("sql.pii", f"{table.name}.{spec.name} is restricted (pii=high)"))
        else:
            used.add((table.name, spec.name))
    return errors


def _meaning_errors(scope: Scope, catalog: Catalog) -> list[ValidationError]:
    """What one SELECT may not do with columns it may read: join freely, count twice, break a rule."""
    facts = Facts(scope, catalog)
    joins = join_errors(facts)
    errors = [*joins, *_check_unused_joins(facts)]
    if not any(e.code == "sql.join_cast" for e in joins):  # compared as text, nothing may repeat
        errors += repeated_rows(facts)
    return [*errors, *level_errors(facts), *_compares_with_itself(scope)]


def _written_again(
    tree: exp.Query,
    catalog: Catalog,
    tables: dict[str, TableSpec],
    row_filters: Sequence[Filter],
    used: frozenset[tuple[str, str]],
) -> ValidatedSql:
    """The query that runs: the checked tree with the caller's filters and the row cap in it."""
    strings, numbers = _filter_literals(tree)
    aggregates = frozenset(
        type(a).__name__.lower() for a in tree.find_all(exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
    )
    read_tables = frozenset(
        tables[t.name.lower()].name for t in tree.find_all(exp.Table) if t.name.lower() in tables
    )
    tree = _without_qualify(tree, catalog.sql_dialect)
    inject_row_filters(tree, tables, row_filters, catalog)
    original_limit = limit_value(tree)
    if original_limit is not None:
        break_ties(tree)
    row_cap = enforce_limit(tree, catalog)
    # Comments are inert in one statement, but model-written text then never reaches the
    # warehouse's query history or the evidence record.
    return ValidatedSql(
        compiled=CompiledQuery.of(tree.sql(dialect=catalog.sql_dialect, comments=False), row_cap),
        columns=used,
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


def metric_errors(metric: MetricSpec, catalog: Catalog) -> list[ValidationError]:
    """The query a metric stands for has to pass the checks every query does."""
    try:
        validate_sql(metric_query(metric, catalog.sql_dialect).sql(catalog.sql_dialect), catalog)
    except SqlValidationFailed as exc:
        return exc.errors
    except SqlglotError as exc:
        return [_error("sql.parse", str(exc).splitlines()[0])]
    return []
