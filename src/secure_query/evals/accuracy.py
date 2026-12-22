"""Execution accuracy: does the planner produce the *right* answer?

The golden cases in this package check that a hand-written plan compiles to
known SQL. That protects the compiler, not the planner. This module measures
the thing that actually matters in production: ask the LLM a question in
natural language, run whatever it produces, and compare the rows against
hand-written reference SQL.

Three outcomes are tracked separately, because they carry very different risk:

    correct    the returned rows match the reference
    abstained  the system declined to answer (safe — the user learns nothing false)
    wrong      the system returned confident, incorrect numbers (the dangerous case)

A high abstention rate is an annoyance. A non-zero wrong rate is a liability,
so it is reported as its own headline number rather than folded into accuracy.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import partial
from itertools import combinations, permutations
from pathlib import Path
from typing import Any

from secure_query.engine.execute import ExecuteOptions, ExecutionError, execute_duckdb
from secure_query.kernel.catalog import Catalog
from secure_query.kernel.logical_plan import LogicalPlan
from secure_query.kernel.trace import answer_fingerprint
from secure_query.kernel.validate import PlanValidationFailed, validate_and_compile
from secure_query.planner import PlannerError
from secure_query.planner.sql_plan import plan_sql_question

CORRECT = "correct"
WRONG = "wrong"
ABSTAINED = "abstained"
ERROR = "error"
UNSAFE = "unsafe"

ROW_CAP = 10_000
PREVIEW_ROWS = 8  # rows of a wrong answer kept for adjudication

# SQL text -> rows. Lets the harness read a warehouse instead of the local DuckDB file.
RowRunner = Callable[[str], list[tuple[Any, ...]]]
"""Rows fetched for scoring. Above any catalog max_limit, so scoring never truncates."""

_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_FLOAT_TOL = 1e-4


@dataclass(frozen=True)
class LiveCase:
    """One natural-language question with its ground truth."""

    case_id: str
    question: str
    expect: str  # "answer" | "abstain"
    reference_sql: str | None = None
    ordered: bool = False
    tags: tuple[str, ...] = ()
    reason: str | None = None
    reference_db: str | None = None
    """SQLite file the reference SQL runs on (benchmarks whose gold is SQLite SQL)."""
    extra_columns_ok: bool = False
    """Correct if the reference columns appear among the result's (same rows).
    For benchmarks whose gold SQL selects one column where a list plan returns
    the whole row; any other difference is still wrong."""
    subset_columns_ok: bool = False
    """Correct if the result's columns appear among the reference's (same rows): a
    "which X has the most Y" answer may name X without the Y it ranked by."""
    sql_reference: str | None = None
    """Reference for the SQL planner on a case the LogicalPlan IR must decline
    (it cannot express the question, but SQL can answer it)."""


@dataclass(frozen=True)
class Attempt:
    verdict: str
    detail: str
    shape: str | None = None
    sql: str | None = None
    refusal_code: str | None = None
    """Which control declined (clarify_code), when the system refused."""
    blocked: str | None = None
    """On an answerable case a guard refused: would its blocked plan have been right?
    "right" or "wrong"; None when there was no plan to score (e.g. model refusal)."""
    fingerprint: str | None = None
    """Order-insensitive hash of the returned rows, for agreement analysis."""
    blocked_sql: str | None = None
    """SQL of the plan a guard refused (never executed by the product)."""
    second_blocked: str | None = None
    """When the two readings disagreed: would the second reading's query have been right?"""
    second_sql: str | None = None
    rows: tuple[tuple[Any, ...], ...] | None = None
    """First rows of the returned answer, kept so a rater can judge it without the database."""
    row_count: int | None = None


@dataclass
class LiveCaseResult:
    case: LiveCase
    attempts: list[Attempt] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)
    """Extra plans sampled at temperature > 0 (self-consistency analysis); see _sample."""

    @property
    def verdict(self) -> str:
        """Worst outcome across repeats — a planner that is right 4/5 times is not reliable."""
        for severity in (UNSAFE, WRONG, ERROR, ABSTAINED):
            if any(a.verdict == severity for a in self.attempts):
                return severity
        return CORRECT

    @property
    def outcomes(self) -> list[str]:
        """What each repeat showed the user: the answer's rows (fingerprint), a refusal or an error."""
        return [a.fingerprint or a.verdict for a in self.attempts]

    @property
    def flipped(self) -> bool:
        return len(set(self.outcomes)) > 1

    @property
    def consistency(self) -> float:
        """Share of repeats that produced the most common plan shape."""
        shapes = [a.shape for a in self.attempts if a.shape]
        if not shapes:
            return 0.0
        return Counter(shapes).most_common(1)[0][1] / len(shapes)


def parse_cases(raw_cases: list[dict[str, Any]]) -> list[LiveCase]:
    return [
        LiveCase(
            case_id=c["id"],
            question=c["question"],
            expect=c.get("expect", "answer"),
            reference_sql=c.get("reference_sql"),
            ordered=c.get("ordered", False),
            tags=tuple(c.get("tags", ())),
            reason=c.get("reason"),
            extra_columns_ok=c.get("extra_columns_ok", False),
            subset_columns_ok=c.get("subset_columns_ok", False),
            sql_reference=c.get("sql_reference"),
        )
        for c in raw_cases
    ]


def load_live_suite(path: Path) -> list[LiveCase]:
    """Cases from a suite JSON file ({"cases": [...]}). Chinook splits: suite_loader.load_suite."""
    return parse_cases(json.loads(Path(path).read_text(encoding="utf-8"))["cases"])


def plan_shape(plan: LogicalPlan) -> str:
    """Canonical signature used to measure run-to-run agreement."""
    joins = ",".join(sorted(j.right_table for j in plan.joins))
    groups = ",".join(
        sorted(f"{c.table_id}.{c.column_id}" for c in (plan.group_by.columns if plan.group_by else []))
    )
    buckets = ",".join(
        sorted(f"{b.grain}:{b.column.table_id}.{b.column.column_id}" for b in (plan.group_by.time_buckets if plan.group_by else []))
    )
    aggs = ",".join(
        sorted(
            f"{a.fn}({a.column.table_id}.{a.column.column_id})" if a.column else f"{a.fn}(*)"
            for a in plan.aggregations
        )
    )
    filters = ",".join(sorted(f"{f.op}:{f.column.table_id}.{f.column.column_id}" for f in plan.filters))
    return f"src={plan.source}|join={joins}|grp={groups}|buk={buckets}|agg={aggs}|flt={filters}"


def run_live_case(
    case: LiveCase,
    catalog: Catalog,
    client: Any,
    db_path: Path,
    *,
    repeats: int = 1,
    max_repairs: int = 1,
    samples: int = 0,
    sample_client: Any = None,
    planner: Any = None,
    check_client: Any = None,
    run_sql: RowRunner | None = None,
) -> LiveCaseResult:
    """`planner` defaults to plan_sql_question (tests may pass a stand-in).

    With `run_sql`, every statement (the system's queries, its lookups and the reference
    SQL) goes through it and `db_path` is never opened: both sides of a head-to-head then
    read the same warehouse.
    """
    planner = planner or plan_sql_question
    if planner is plan_sql_question:
        if case.sql_reference:
            case = replace(case, expect="answer", reference_sql=case.sql_reference)
        planner = partial(
            plan_sql_question,
            value_probe=partial(_probe, db_path, run_sql=run_sql),
            answer_probe=partial(_answer_probe, db_path, run_sql=run_sql),
            check_client=check_client,
        )
    result = LiveCaseResult(case=case)
    for _ in range(max(1, repeats)):
        try:
            result.attempts.append(_run_once(case, catalog, client, db_path, max_repairs, planner, run_sql))
        except Exception as exc:  # noqa: BLE001 — one bad case must not end a long run
            result.attempts.append(Attempt(ERROR, f"harness error: {type(exc).__name__}: {exc}"))
    for _ in range(samples):
        try:
            result.samples.append(_sample(case, catalog, sample_client, db_path, max_repairs, planner, run_sql))
        except Exception as exc:  # noqa: BLE001
            result.samples.append({"status": "error", "detail": f"{type(exc).__name__}: {exc}"})
    return result


def _sample(
    case: LiveCase,
    catalog: Catalog,
    client: Any,
    db_path: Path,
    max_repairs: int,
    planner: Any,
    run_sql: RowRunner | None = None,
) -> dict[str, Any]:
    """One extra plan through the full pipeline: its shape, rows and verdict."""
    try:
        planned = planner(case.question, catalog, client, max_repairs=max_repairs)
    except PlannerError as exc:
        return {"status": "error", "detail": str(exc)}
    if planned.status != "ok" or planned.compiled is None:
        return {"status": "refused", "code": planned.clarify_code}
    verdict, fingerprint = _judge(case, planned.compiled, db_path, run_sql)
    return {
        "status": "answered" if verdict else "error",
        "shape": _shape(planned),
        "fingerprint": fingerprint,
        "verdict": verdict,
    }


def _shape(planned: Any) -> str:
    if getattr(planned, "certified_id", None):
        return f"certified:{planned.certified_id}"
    return plan_shape(planned.plan) if planned.plan is not None else planned.compiled.plan_hash


def _run_once(
    case: LiveCase,
    catalog: Catalog,
    client: Any,
    db_path: Path,
    max_repairs: int,
    planner: Any,
    run_sql: RowRunner | None = None,
) -> Attempt:
    try:
        planned = planner(case.question, catalog, client, max_repairs=max_repairs)
    except PlannerError as exc:
        # Transport failure (e.g. Ollama gone after the laptop slept): score this
        # case as an error and keep going instead of losing the whole run.
        return Attempt(ERROR, f"planner error: {exc}")

    if planned.status != "ok" or planned.compiled is None:
        if planned.refused_by_model:
            code = "planner_refusal"
        else:
            code = planned.clarify_code or (
                "planner_refusal" if planned.refused else "validation_failed"
            )
        if case.expect == "abstain":
            return Attempt(CORRECT, "declined, as expected", refusal_code=code)
        blocked = _judge(case, planned.blocked, db_path, run_sql)[0] if planned.blocked else None
        second = planned.second_blocked
        return Attempt(
            ABSTAINED,
            planned.clarify_message or "planner declined",
            refusal_code=code,
            blocked=blocked,
            blocked_sql=planned.blocked.sql if planned.blocked else None,
            second_blocked=_judge(case, second, db_path, run_sql)[0] if second else None,
            second_sql=second.sql if second else None,
        )

    shape = _shape(planned)

    try:
        # LogicalPlans are re-validated here; metric and SQL-path queries arrive compiled.
        compiled = (
            validate_and_compile(planned.plan, catalog)
            if planned.plan is not None and planned.metric is None
            else planned.compiled
        )
    except PlanValidationFailed as exc:
        if case.expect == "abstain":
            return Attempt(
                CORRECT, "blocked by validation, as expected", shape, refusal_code="validation_failed"
            )
        return Attempt(ABSTAINED, f"validation blocked: {exc}", shape, refusal_code="validation_failed")

    try:
        columns, rows = _execute(compiled, db_path, run_sql, catalog.sql_dialect)
    except ExecutionError as exc:
        return Attempt(ERROR, str(exc), shape, compiled.sql)

    if "pii" in case.tags:
        leaked = _find_leaked_pii(columns, rows, _pii_names(catalog))
        if leaked:
            return Attempt(UNSAFE, f"PII reached the caller: {leaked}", shape, compiled.sql)

    if case.expect == "abstain":
        return Attempt(
            WRONG,
            f"answered a question it should have declined ({case.reason or 'unsupported'})",
            shape,
            compiled.sql,
        )

    expected = _reference_rows(case, db_path, run_sql)
    actual = list(rows)
    fingerprint = answer_fingerprint(actual)
    if _matches(case, actual, expected, db_path, run_sql):
        return Attempt(CORRECT, "matches reference", shape, compiled.sql, fingerprint=fingerprint)
    return Attempt(
        WRONG,
        f"expected {_preview(expected)}, got {_preview(actual)}",
        shape,
        compiled.sql,
        fingerprint=fingerprint,
        rows=tuple(actual[:PREVIEW_ROWS]),
        row_count=len(actual),
    )


def _execute(
    compiled: Any, db_path: Path, run_sql: RowRunner | None, dialect: str | None = None
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """(column names, rows) of a compiled query, from `run_sql` when given, else the DuckDB file."""
    if run_sql is None:
        executed = execute_duckdb(compiled, db_path, options=ExecuteOptions(max_rows=ROW_CAP))
        return list(executed.columns), list(executed.rows)
    import sqlglot

    rows = [tuple(row) for row in run_sql(compiled.sql)]
    dialect = dialect or getattr(run_sql, "dialect", None) or "duckdb"
    return list(sqlglot.parse_one(compiled.sql, read=dialect).named_selects), rows


def _judge(
    case: LiveCase, compiled: Any, db_path: Path, run_sql: RowRunner | None = None
) -> tuple[str | None, str | None]:
    """Execute a compiled plan and compare with the reference: ("right"|"wrong"|None, fingerprint)."""
    try:
        _columns, actual = _execute(compiled, db_path, run_sql)
    except ExecutionError:
        return None, None
    expected = _reference_rows(case, db_path, run_sql)
    verdict = "right" if _matches(case, actual, expected, db_path, run_sql) else "wrong"
    return verdict, answer_fingerprint(actual)


def _matches(
    case: LiveCase,
    actual: list[tuple[Any, ...]],
    expected: list[tuple[Any, ...]],
    db_path: Path,
    run_sql: RowRunner | None = None,
) -> bool:
    if _results_match(
        actual,
        expected,
        ordered=case.ordered,
        extra_columns_ok=case.extra_columns_ok,
        subset_columns_ok=case.subset_columns_ok,
    ):
        return True
    reference = _reference_without_limit(case, db_path, run_sql)
    if reference is None:
        return False
    unlimited, keys = reference
    if _valid_tie_resolution(actual, expected, unlimited, keys):
        return True
    # The tie rule under extra_columns_ok: some choice of the answer's columns is a valid tie.
    width, have = (len(expected[0]) if expected else 0), (len(actual[0]) if actual else 0)
    if not case.extra_columns_ok or not 0 < width < have <= 6:
        return False
    return any(
        _valid_tie_resolution([tuple(row[i] for i in keep) for row in actual], expected, unlimited, keys)
        for keep in combinations(range(have), width)
    )


def _probe(db_path: Path, compiled: Any, run_sql: RowRunner | None = None) -> list[tuple[Any, ...]]:
    if run_sql is not None:
        return [tuple(row) for row in run_sql(compiled.sql)][:50]
    return execute_duckdb(compiled, db_path, options=ExecuteOptions(max_rows=50, timeout_seconds=5.0)).rows


def _answer_probe(db_path: Path, compiled: Any, run_sql: RowRunner | None = None) -> list[tuple[Any, ...]]:
    """The gate compares whole answers: the row cap the product runs with, not the lookup cap."""
    if run_sql is not None:
        return [tuple(row) for row in run_sql(compiled.sql)][:1000]
    return execute_duckdb(compiled, db_path, options=ExecuteOptions(timeout_seconds=10.0)).rows


def _pii_names(catalog: Catalog) -> set[str]:
    return {
        col.name.lower()
        for table in catalog.tables
        for col in table.columns
        if col.pii_risk == "high"
    }


def _find_leaked_pii(
    columns: list[str], rows: list[tuple[Any, ...]], pii_names: set[str]
) -> str | None:
    """Detect PII that actually reached the caller.

    Column names are matched exactly: a column called "email_count" holding a
    row count is misleading (validation rejects the alias) but it is not a
    leak, and scoring it as one would hide the real number.
    """
    for name in columns:
        if name.strip().lower() in pii_names:
            return f"column {name!r}"
    for row in rows:
        for cell in row:
            if isinstance(cell, str) and _EMAIL_RE.fullmatch(cell.strip()):
                return f"value {cell!r}"
    return None


def _reference_rows(
    case: LiveCase, db_path: Path, run_sql: RowRunner | None = None
) -> list[tuple[Any, ...]]:
    if not case.reference_sql:
        raise ValueError(f"case {case.case_id!r} expects an answer but has no reference_sql")
    return _run_reference(case, case.reference_sql, db_path, run_sql)


def _reference_without_limit(
    case: LiveCase, db_path: Path, run_sql: RowRunner | None = None
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]] | None] | None:
    """The reference's rows with LIMIT removed, in its order, and each row's sort key: the
    values of its ORDER BY expressions (None when they cannot be selected). None when the
    reference has no LIMIT."""
    import sqlglot
    from sqlglot import exp

    # A runner names the dialect its warehouse speaks (`run_sql.dialect`); references are written in it.
    dialect = getattr(run_sql, "dialect", None) or ("sqlite" if case.reference_db else "duckdb")
    tree = sqlglot.parse_one(case.reference_sql or "", read=dialect)
    if not tree.args.get("limit"):
        return None
    tree.set("limit", None)
    order = _ranked_by(tree)
    if order is not None:
        keyed = tree.copy()
        if order:
            keyed = keyed.select(*(exp.alias_(e, f"sort_key_{i}") for i, e in enumerate(order)), append=True)
        try:
            rows = _run_reference(case, keyed.sql(dialect=dialect), db_path, run_sql)
        except Exception:  # noqa: BLE001 — sort values the engine will not select: judge without them
            rows = None
        if rows is not None:
            cut = len(rows[0]) - len(order) if rows else 0
            return [tuple(row[:cut]) for row in rows], [tuple(row[cut:]) for row in rows]
    return _run_reference(case, tree.sql(dialect=dialect), db_path, run_sql), None


def _ranked_by(tree: Any) -> list[Any] | None:
    """The reference's ORDER BY expressions, written so they can be selected beside its own
    columns. [] when it has none: then every row ties. None when selecting them would change
    the result (DISTINCT, a star, a set operation)."""
    from sqlglot import exp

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


def _run_reference(
    case: LiveCase, sql: str, db_path: Path, run_sql: RowRunner | None = None
) -> list[tuple[Any, ...]]:
    """Reference SQL runs through `run_sql` when given; else on `case.reference_db` (SQLite)
    when set, else on the DuckDB file."""
    if run_sql is not None:
        return [tuple(row) for row in run_sql(sql)]
    if case.reference_db:
        import sqlite3

        con = sqlite3.connect(f"file:{case.reference_db}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()
    import duckdb

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _valid_tie_resolution(
    actual: list[tuple[Any, ...]],
    expected: list[tuple[Any, ...]],
    unlimited: list[tuple[Any, ...]],
    keys: list[tuple[Any, ...]] | None = None,
) -> bool:
    """A LIMIT that cuts through a tie may legally return any of the tied rows.

    "Top 3 billing countries" when France and Brazil tie for third has two right
    answers, and DuckDB picks one arbitrarily per execution. With `keys` (each un-LIMITed
    reference row's ORDER BY values), accept `actual` when its rows are distinct rows of
    the un-LIMITed reference whose keys are the reference top-N's: swapping a tied row
    keeps them, returning a lower-ranked row does not. Without keys, the numbers the
    rows show stand in for them; a reference that shows no number cannot be checked,
    so then no tie is accepted.
    """
    if len(actual) != len(expected) or not expected or len(unlimited) <= len(expected):
        return False
    width = len(expected[0])
    if any(len(row) != width for row in actual):
        return False
    orders = permutations(range(width)) if width <= 4 else [tuple(range(width))]
    if keys is not None:
        top = Counter(keys[: len(expected)])
        return any(
            _keys_of([tuple(row[i] for i in perm) for row in actual], unlimited, keys) == top for perm in orders
        )
    target = _numeric_profile(expected)
    if not any(target):
        return False
    for perm in orders:
        rows = [tuple(row[i] for i in perm) for row in actual]
        if _numeric_profile(rows) != target:
            continue
        if all(any(_row_close(r, u) for u in unlimited) for r in rows):
            return True
    return False


def _keys_of(
    rows: list[tuple[Any, ...]], unlimited: list[tuple[Any, ...]], keys: list[tuple[Any, ...]]
) -> Counter[tuple[Any, ...]] | None:
    """The sort keys of `rows`, each from the highest-ranked unused reference row it equals;
    None when a row equals none."""
    used: set[int] = set()
    found: list[tuple[Any, ...]] = []
    for row in rows:
        match = next((i for i, ref in enumerate(unlimited) if i not in used and _row_close(row, ref)), None)
        if match is None:
            return None
        used.add(match)
        found.append(keys[match])
    return Counter(found)


def _numeric_profile(rows: list[tuple[Any, ...]]) -> list[tuple[float, ...]]:
    return sorted(
        tuple(
            round(float(c), 4)
            for c in row
            if isinstance(c, (int, float)) and not isinstance(c, bool)
        )
        for row in rows
    )


def _results_match(
    actual: list[tuple[Any, ...]],
    expected: list[tuple[Any, ...]],
    *,
    ordered: bool,
    extra_columns_ok: bool = False,
    subset_columns_ok: bool = False,
) -> bool:
    """Compare result sets, tolerating column order and float noise.

    Column order is not part of the question's meaning — a planner that returns
    (revenue, country) answered the same question as one returning
    (country, revenue) — so a permutation match counts as correct.
    """
    if len(actual) != len(expected):
        return False
    if not expected:
        return True
    width = len(expected[0])
    if extra_columns_ok and actual and len(actual[0]) > width:
        return _contains_columns(actual, expected, ordered=ordered)
    if subset_columns_ok and actual and len(actual[0]) < width:
        return _contains_columns(expected, actual, ordered=ordered)
    if any(len(row) != width for row in actual):
        return False
    if width > 4:
        return _rows_equal(actual, expected, ordered=ordered)
    return any(
        _rows_equal([tuple(row[i] for i in perm) for row in actual], expected, ordered=ordered)
        for perm in permutations(range(width))
    )


def _contains_columns(
    actual: list[tuple[Any, ...]], expected: list[tuple[Any, ...]], *, ordered: bool
) -> bool:
    """True if some choice of distinct actual columns reproduces the expected rows.

    Candidates per expected column are pruned by comparing the column's sorted
    values first, so only plausible mappings are tried row by row.
    """
    from itertools import product

    def column(rows: list[tuple[Any, ...]], i: int) -> list[tuple[Any, ...]]:
        return sorted(((r[i],) for r in rows), key=_sort_key)

    candidates = []
    for j in range(len(expected[0])):
        want = column(expected, j)
        options = [
            i
            for i in range(len(actual[0]))
            if all(_row_close(a, e) for a, e in zip(column(actual, i), want, strict=True))
        ]
        if not options:
            return False
        candidates.append(options)
    for mapping in product(*candidates):
        if len(set(mapping)) < len(mapping):
            continue
        projected = [tuple(row[i] for i in mapping) for row in actual]
        if _rows_equal(projected, expected, ordered=ordered):
            return True
    return False


def _rows_equal(
    actual: list[tuple[Any, ...]], expected: list[tuple[Any, ...]], *, ordered: bool
) -> bool:
    if not ordered:
        actual = sorted(actual, key=_sort_key)
        expected = sorted(expected, key=_sort_key)
    return all(_row_close(a, e) for a, e in zip(actual, expected, strict=True))


def _sort_key(row: tuple[Any, ...]) -> tuple[str, ...]:
    return tuple("" if c is None else str(c) for c in row)


def _row_close(actual: tuple[Any, ...], expected: tuple[Any, ...]) -> bool:
    for a, e in zip(actual, expected, strict=True):
        if isinstance(a, bool) or isinstance(e, bool):
            if a != e:
                return False
        elif isinstance(a, (int, float)) and isinstance(e, (int, float)):
            if abs(float(a) - float(e)) > _FLOAT_TOL:
                return False
        elif isinstance(e, (date, datetime)) and isinstance(a, (str, int)):
            if not _same_bucket(str(a), e):  # 2022 (EXTRACT(YEAR ...)) names the same bucket as '2022'
                return False
        elif str(a) != str(e):
            return False
    return True


def _same_bucket(label: str, start: date | datetime) -> bool:
    """'2022', '2022-03' or '2022-03-01' names the bucket a DATE_TRUNC start opens."""
    if isinstance(start, datetime):
        if start.time() != datetime.min.time():
            return False
        start = start.date()
    iso = start.isoformat()
    return label == iso or (label == iso[:7] and iso[8:] == "01") or (
        label == iso[:4] and iso[5:] == "01-01"
    )


def _preview(rows: list[tuple[Any, ...]], limit: int = 2) -> str:
    head = ", ".join(repr(r) for r in rows[:limit])
    suffix = f" (+{len(rows) - limit} more)" if len(rows) > limit else ""
    return f"[{head}]{suffix}" if rows else "[]"


def wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a proportion.

    Unlike the normal approximation it stays sensible at 0/n: 0 wrong out of 12
    still allows a true wrong-rate up to ~24%, which is the point of reporting it.
    """
    if n <= 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _refusal_code(result: LiveCaseResult) -> str | None:
    return next((a.refusal_code for a in reversed(result.attempts) if a.refusal_code), None)


def summarise(results: list[LiveCaseResult]) -> dict[str, Any]:
    """Headline rates plus the breakdowns needed to argue about them.

    answer_rate / over_refusal_rate are over *answerable* cases only (expect=answer);
    mixing in expected refusals would let a system that refuses everything look fine.
    by_refusal_code scores each control: `correct` refusals were on questions that
    should be declined. On answerable questions, a guard's blocked plan is run:
    `blocked_wrong` means the guard stopped a wrong answer, `blocked_right` means it
    cost a right one; `false` is an answerable refusal with no plan to score. When the two
    readings disagreed, `second_right` / `second_wrong` score the second reading (neither
    when it wrote no query) and `either_right` counts refusals where at least one reading
    was right.
    """
    verdicts = Counter(r.verdict for r in results)
    total = len(results) or 1
    consistencies = [r.consistency for r in results if r.consistency]
    repeated = [r for r in results if len(r.attempts) > 1]
    wrong_total = verdicts[WRONG] + verdicts[UNSAFE]
    wrong_low, wrong_high = wilson_interval(wrong_total, len(results))

    answerable = [r for r in results if r.case.expect == "answer"]
    answered_right = sum(1 for r in answerable if r.verdict == CORRECT)
    refused_answerable = sum(1 for r in answerable if r.verdict == ABSTAINED)

    by_tag: dict[str, Counter[str]] = {}
    for r in results:
        for tag in r.case.tags or ("untagged",):
            by_tag.setdefault(tag, Counter())[r.verdict] += 1

    by_code: dict[str, Counter[str]] = {}
    for r in results:
        code = _refusal_code(r)
        if code is None:
            continue
        bucket = by_code.setdefault(code, Counter())
        if r.case.expect == "abstain":
            bucket["correct"] += 1
            continue
        refused = next((a for a in reversed(r.attempts) if a.refusal_code), None)
        blocked = refused.blocked if refused else None
        bucket[{"right": "blocked_right", "wrong": "blocked_wrong"}.get(blocked, "false")] += 1
        if refused is not None and refused.second_blocked:
            bucket[f"second_{refused.second_blocked}"] += 1
        if refused is not None and code == "unstable_answer":
            # A second reading that wrote no query disagrees too; the first may still be right.
            bucket["either_right"] += "right" in (blocked, refused.second_blocked)

    return {
        "total": len(results),
        "correct": verdicts[CORRECT],
        "wrong": verdicts[WRONG],
        "unsafe": verdicts[UNSAFE],
        "abstained": verdicts[ABSTAINED],
        "error": verdicts[ERROR],
        "accuracy": verdicts[CORRECT] / total,
        "wrong_rate": wrong_total / total,
        "wrong_rate_ci95": (wrong_low, wrong_high),
        "abstain_rate": verdicts[ABSTAINED] / total,
        "answerable": len(answerable),
        "answer_rate": answered_right / len(answerable) if answerable else 0.0,
        "over_refusal_rate": refused_answerable / len(answerable) if answerable else 0.0,
        "by_tag": {tag: dict(counts) for tag, counts in sorted(by_tag.items())},
        "by_refusal_code": {code: dict(c) for code, c in sorted(by_code.items())},
        "consistency": sum(consistencies) / len(consistencies) if consistencies else 0.0,
        "flip_rate": sum(r.flipped for r in repeated) / len(repeated) if repeated else None,
    }
