"""SQL planner path: the model writes SQL in the catalog's dialect; the kernel validates and regenerates it.

The production NL path (ADR 005). The model's text never runs: kernel.sql_validate parses it, resolves
every column against the catalog, enforces policy and emits the SQL that runs.
"""

from __future__ import annotations

import bisect
import itertools
import json
import math
import re
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import partial
from typing import Any, Literal

import sqlglot
from sqlglot import exp

from secure_query.kernel.catalog import Catalog, CertifiedQuery
from secure_query.kernel.errors import SourceUnavailable, SqlValidationFailed, sql_error
from secure_query.kernel.explain import explain_difference
from secure_query.kernel.filters import Filter
from secure_query.kernel.limits import whole_list
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.rules import period_errors, with_metrics
from secure_query.kernel.sql_validate import validate_sql
from secure_query.kernel.trace import answer_fingerprint, comparable
from secure_query.planner.agree import fuller_answer, names_cross
from secure_query.planner.clarify import ClarifyCode, named_metrics
from secure_query.planner.llm import LLMClient
from secure_query.planner.result import PlannerResult
from secure_query.planner.sql_values import (
    ValueProbe,
    case_insensitive_like,
    ground_literals,
    missing_as_null,
    nulls_last,
    show_ranking_measure,
    similar_stored,
    stored_elsewhere,
    unmatched_filters,
    unmatched_literals,
)

SQL_SYSTEM_PROMPT = """You translate a question into ONE read-only {dialect} SQL query over an approved catalog.
Output a single JSON object and nothing else:
  {"sql": "<one SELECT statement>"}
or, when the catalog cannot answer the question exactly:
  {"cannot_answer": true, "reason": "<one short sentence>"}

Rules:
- Use only the tables and columns listed in the catalog. {quoting}
- Join only along the listed relationships, with explicit JOIN ... ON a.key = b.key.
  A path through other tables counts (a -> b -> c). Two tables that point to the same
  column may be joined on their pointing columns.
- Never read columns marked [pii=high], not even in WHERE or ORDER BY. If the question
  needs one, refuse.
- Return exactly the columns the question asks for. Use DISTINCT when it asks for
  distinct or different values.
- For "which X has the most/least ...", return that one X (ORDER BY ... LIMIT 1).
- For "each"/"every"/"all" groups, return every group (no small LIMIT).
- Refuse only when the catalog truly lacks what the question needs: no listed table or
  column holds it, or no chain of listed relationships connects the tables. Then return
  cannot_answer instead of a nearby query.
- Do not refuse over wording or types. A column whose name is a synonym or abbreviation
  of the question's word is that column. A number or date stored as text can be CAST.
  Any column not marked [pii=high] may be read.
- Never write INSERT, UPDATE, DELETE, DDL, PRAGMA, ATTACH, COPY or table functions.
"""


_DIALECT_NAMES = {"duckdb": "DuckDB", "postgres": "PostgreSQL", "databricks": "Databricks"}
# In Databricks/Spark SQL "x" is a string literal, so identifiers take backticks.
_QUOTING = {"databricks": 'Quote identifiers with backticks (`Name`); "..." is a string.'}



def relevant_tables_line(relevant_tables: Sequence[str]) -> str:
    if not relevant_tables:
        return ""
    return f"Likely relevant tables: {', '.join(relevant_tables)}\n\n"

def sql_system_prompt(dialect: str) -> str:
    return SQL_SYSTEM_PROMPT.replace("{dialect}", _DIALECT_NAMES.get(dialect, dialect)).replace(
        "{quoting}", _QUOTING.get(dialect, "Double-quote identifiers.")
    )


def build_sql_prompt(
    question: str, catalog: Catalog, relevant_tables: Sequence[str] = (), example: CertifiedQuery | None = None
) -> str:
    shown = (
        f"An analyst's approved query for a similar question ({example.question}):\n"
        f"{' '.join(example.sql.split())}\n"
        "Write the query that answers the question below. Use the approved one unchanged only if it "
        "answers this question exactly.\n\n"
        if example is not None
        else ""
    )
    return (
        "Approved catalog (tables/columns/joins only — no row data):\n"
        f"{catalog.planner_summary()}\n\n"
        f"{relevant_tables_line(relevant_tables)}"
        f"{shown}"
        f"Question:\n{question}\n\n"
        'Return only the JSON object: {"sql": ...} or {"cannot_answer": true, ...}'
        + (' or {"certified": "<id>"}.' if catalog.certified else ".")
    )


def _parse(raw: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("output must be a JSON object")
    return data


_DIFFERENT = "Two independent readings of this question returned different answers, so I won't guess."
_ONE_ANSWER = "Only one of two independent readings of this question produced an answer, so I won't guess."
_ASK_AGAIN = "Name the exact measure, filters or time period and ask again."


def _disagreement(one: str, other: str | None, catalog: Catalog) -> tuple[str, tuple[str, ...]]:
    """The refusal's words, and the kinds of difference they name (all that the trace keeps)."""
    if other is None:
        return f"{_ONE_ANSWER} {_ASK_AGAIN}", ()
    try:
        # Validated again without the caller's row filters: a policy is not a difference in reading.
        mine, theirs = (validate_sql(sql, catalog).compiled for sql in (one, other))
        found = explain_difference(mine, theirs, catalog.sql_dialect)
    except (SqlValidationFailed, sqlglot.errors.SqlglotError):
        found = []
    if not found:
        return f"{_DIFFERENT} {_ASK_AGAIN}", ()
    named = " ".join(said for _, said in found)
    return f"{_DIFFERENT} {named} Say which you mean and ask again.", tuple(dict.fromkeys(kind for kind, _ in found))


_NUMBER = re.compile(r"^\s*-?\d+(\.\d+)?\s*$")


def _model_width(sql: str, dialect: str) -> int | None:
    """How many columns the model's own SELECT has; the kernel only appends after them."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return None
    if not isinstance(tree, exp.Select) or any(isinstance(e, exp.Star) for e in tree.expressions):
        return None
    return len(tree.expressions)


def _unnamed(sql: str, dialect: str) -> str | None:
    """The compiled query with its table and output aliases replaced by their positions."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return None
    tables: dict[str, str] = {}
    for i, table in enumerate(tree.find_all(exp.Table)):
        if table.alias:
            tables[table.alias] = f"_t{i}"
            table.set("alias", exp.TableAlias(this=exp.to_identifier(f"_t{i}")))
    for column in tree.find_all(exp.Column):
        if column.table in tables:
            column.set("table", exp.to_identifier(tables[column.table]))
    if isinstance(tree, exp.Select):
        names: dict[str, str] = {}
        for i, projection in enumerate(tree.expressions):
            if isinstance(projection, exp.Alias):
                names[projection.alias] = f"_c{i}"
                projection.set("alias", exp.to_identifier(f"_c{i}"))
        order = tree.args.get("order")
        for column in order.find_all(exp.Column) if order else ():  # ORDER BY names an output column
            if not column.table and column.name in names and column.find_ancestor(exp.Select) is tree:
                column.set("this", exp.to_identifier(names[column.name]))
    return tree.sql(dialect=dialect)


def _same_query(one: Any, other: Any, dialect: str) -> bool:
    """Two compiled queries that differ at most in their names give the same answer."""
    if one is None or other is None:
        return False
    if one.sql == other.sql:
        return True
    unnamed = _unnamed(one.sql, dialect)
    return unnamed is not None and unnamed == _unnamed(other.sql, dialect)


class _OncePerQuery:
    """A probe that runs each distinct query once and gives every caller that result.

    Within one question the readings repeat each other's value lookups and, when they agree,
    the answer query itself; a later or concurrent caller waits for the first run instead
    of sending the same statement again. A failure is shared the same way.

    A warehouse adds floating-point amounts in another order on every run, so one total of 2.7
    billion comes back with other cents. A float within a billionth of one this question already
    saw is that one. Whole numbers stay as they are: an order number matches to its last digit.
    """

    def __init__(self, probe: ValueProbe) -> None:
        self._probe = probe
        self._runs: dict[tuple[str, str], Future] = {}
        self._lock = threading.Lock()
        self._floats: list[float] = []  # sorted
        self.unavailable: SourceUnavailable | None = None

    def _settled(self, value: Any) -> Any:
        if isinstance(value, Decimal) and value.is_finite():
            value = int(value) if value == int(value) else float(value)
        if not isinstance(value, float) or not math.isfinite(value) or value == int(value):
            return value
        i = bisect.bisect_left(self._floats, value)
        for near in self._floats[max(i - 1, 0) : i + 1]:
            if math.isclose(value, near, rel_tol=1e-9):
                return near
        self._floats.insert(i, value)
        return value

    def __call__(self, compiled: Any) -> Sequence[tuple[Any, ...]]:
        key = compiled.sql
        with self._lock:
            first = key not in self._runs
            run = self._runs.setdefault(key, Future())
        if first:
            try:
                rows = self._probe(compiled)
                with self._lock:
                    run.set_result([tuple(self._settled(v) for v in row) for row in rows])
            except BaseException as exc:  # noqa: BLE001 — raised to every caller by result()
                if isinstance(exc, SourceUnavailable):
                    self.unavailable = exc
                run.set_exception(exc)
        return run.result()


def _probe_fingerprint(
    probe: ValueProbe, compiled: Any, width: int | None = None, distinct: bool = False
) -> str | None:
    """Fingerprint of one probe run; None when there is nothing to run or it fails.

    The gate compares what each reading answered: its own first `width` columns (a ranking
    measure the kernel appended is evidence, not the answer), with a number stored as text
    equal to the number. Two readings that name the same winner by different measures agree.
    `distinct` compares the rows as a set.
    """
    if compiled is None:
        return None
    try:
        rows = probe(compiled)
    except Exception:  # noqa: BLE001 — a query that cannot run is not a confirmed answer
        return None
    cell = lambda v: float(v) if isinstance(v, str) and _NUMBER.match(v) else v  # noqa: E731
    cut = [tuple(cell(v) for v in row[:width]) for row in rows]
    return answer_fingerprint(list({repr(row): row for row in cut}.values()) if distinct else cut)


def _cell(value: Any) -> str:
    """A value as the gate compares it: a number, stored as text or not, rounded."""
    if isinstance(value, str) and _NUMBER.match(value):
        value = float(value)
    return comparable(value)


def _columns_holding(
    more: list[tuple[str, ...]], fewer: list[tuple[str, ...]], taken: Sequence[tuple[int, ...]] = ()
) -> tuple[int, ...] | None:
    """The columns of `more` that hold the rows of `fewer`, as many times each; not those in `taken`."""
    values = [sorted(column) for column in zip(*more)]
    found = [[c for c, held in enumerate(values) if held == sorted(column)] for column in zip(*fewer)]
    want = Counter(fewer)
    for columns in itertools.islice(itertools.product(*found), 64):  # columns holding the same values
        if len(set(columns)) == len(columns) and columns not in taken:
            if Counter(tuple(row[c] for c in columns) for row in more) == want:
                return columns
    return None


def _side_by_side(probe: ValueProbe, wide: Any, long: Any) -> bool:
    """True when `wide` holds the same numbers as `long` in another layout.

    Asked how a total changed from 2021 to 2022, one reading has a column for each year and the
    other a row for each. Taken one year at a time, the rows of `long` are columns of `wide`.
    """
    if wide is None or long is None:
        return False
    try:
        across, down = ([tuple(_cell(v) for v in row) for row in probe(q)] for q in (wide, long))
    except Exception:  # noqa: BLE001 — a query that cannot run confirms nothing
        return False
    if not across or len(down) <= len(across) or len(down[0]) < 2:
        return False
    for period in range(len(down[0])):
        parts: dict[str, list[tuple[str, ...]]] = {}
        for row in down:
            parts.setdefault(row[period], []).append(row[:period] + row[period + 1 :])
        taken: list[tuple[int, ...]] = []
        for part in parts.values():
            columns = _columns_holding(across, part, taken)
            if columns is None:
                break
            taken.append(columns)
        else:
            return True
    return False


def _same_long_list(probe: ValueProbe, one: Any, other: Any, dialect: str) -> bool:
    """True when both answers were cut at the row limit and the whole lists hold the same.

    The first 10,000 rows of one list sorted two ways are different rows. The warehouse then says
    what each whole list holds: as many rows, and in every column (or every one the shorter answer
    shows) as many values, as many different ones, the same lowest and highest.
    """
    held = []
    for query in (one, other):
        whole = whole_list(query, dialect) if query is not None else None
        if whole is None:
            return False
        try:
            if len(probe(query)) < query.row_cap:
                return False
            count, *row = probe(whole)[0]
        except Exception:  # noqa: BLE001 — a query that cannot run confirms nothing
            return False
        if count <= query.row_cap:  # a limit inside the query cut it
            return False
        row = [_cell(v) for v in row]
        held.append(Counter((count, *row[i : i + 4]) for i in range(0, len(row), 4)))
    return not held[0] - held[1] or not held[1] - held[0]


def _shows_more(probe: ValueProbe, wide: Any, narrow: Any) -> bool:
    """True when `wide` answers what `narrow` does and shows more columns.

    Each of the narrower answer's columns is one of the wider answer's, and the wider answer
    cut to those columns has the same rows, as many times each: the same templates, one with
    the type code the question names. One value is too little to tell (a count of 2 and an id
    of 2), so the narrower answer needs two.
    """
    try:
        more, fewer = probe(wide), probe(narrow)
    except Exception:  # noqa: BLE001 — a query that cannot run confirms nothing
        return False
    if len(more) != len(fewer) or len(fewer) * len(fewer[0] if fewer else ()) < 2:
        return False
    more = [tuple(_cell(v) for v in row) for row in more]
    fewer = [tuple(_cell(v) for v in row) for row in fewer]
    return len(more[0]) > len(fewer[0]) and _columns_holding(more, fewer) is not None


def _repeats(probe: ValueProbe, many: Any, once: Any) -> bool:
    """True when `many` answers what `once` does with some rows repeated.

    `once` shows each of its rows once, and `many` shows the same rows, some more than once: one
    reading wrote DISTINCT and the other did not. The rows as the query returns them are served
    (PLAN P24). When both repeat rows, differently, they disagree.
    """
    if many is None or once is None:
        return False
    try:
        more, fewer = probe(many), probe(once)
    except Exception:  # noqa: BLE001 — a query that cannot run confirms nothing
        return False
    more = [tuple(_cell(v) for v in row) for row in more]
    fewer = [tuple(_cell(v) for v in row) for row in fewer]
    return len(more) > len(fewer) == len(set(fewer)) and set(more) == set(fewer)

def _no_stored_value(table: str, column: str, value: str, similar: Sequence[str]) -> str:
    """What the person asking is told; `similar` are stored values they are allowed to read."""
    close = f" Stored values close to it: {', '.join(repr(s) for s in similar)}." if similar else ""
    return f"No stored {table}.{column} equals {value!r}, so I won't answer with a guess.{close}"


def _filter_text(table: str, column: str, operator: str, value: str) -> str:
    return f"{table}.{column} {operator} {value if operator == '=' else repr(value)}"


class _NoStoredValue(Exception):
    def __init__(self, messages: list[str]) -> None:
        super().__init__("; ".join(messages))
        self.messages = messages


def plan_sql_question(
    question: str,
    catalog: Catalog,
    client: LLMClient,
    *,
    max_repairs: int = 1,
    row_filters: Sequence[Filter] = (),
    prompt_catalog: Catalog | None = None,
    relevant_tables: Sequence[str] = (),
    value_probe: ValueProbe | None = None,
    check_client: LLMClient | None = None,
    answer_probe: ValueProbe | None = None,
) -> PlannerResult:
    """Ask for SQL, validate it, allow `max_repairs` repairs with the validator's errors.

    With `value_probe`, string literals are grounded against stored values first, and a
    literal no stored value equals costs the repair round: the model is told the value and
    which other column stores it, never a stored value. If one is still left, the answer
    would be empty or partial because of a guess, so the question is refused
    (`no_stored_value`) and the person asking is shown close stored values.

    With `check_client` (a sampling client) and `value_probe`, the question is planned a
    second time independently and both queries are run: different answers mean the model
    is guessing, so it refuses instead (self-consistency; measured on BIRD it beats the
    keyword guards on both answer rate and precision). The second reading runs beside the
    first, so the gate costs one wait, not two.

    `answer_probe` runs the two readings for that comparison. It should return as many rows
    as the answer itself may hold; `value_probe` (small, for value lookups) is the fallback,
    and two answers that only differ after its last row would then pass as equal.

    Each probe runs a distinct query once per question, shared by both readings. When the database
    cannot be reached (`SourceUnavailable`), that is raised: it is not the question's fault.
    """
    shared = _OncePerQuery(value_probe) if value_probe is not None else None
    answers = _OncePerQuery(answer_probe) if answer_probe is not None else shared
    reading = partial(
        _Reading,
        question,
        catalog,
        max_repairs=max_repairs,
        row_filters=row_filters,
        prompt_catalog=prompt_catalog,
        relevant_tables=relevant_tables,
        value_probe=shared,
        answer_probe=answers,
    )
    if check_client is None or shared is None or answers is None:
        return reading(client, answer_probe=None).run()
    pool = ThreadPoolExecutor(max_workers=1)
    second = pool.submit(reading(check_client).run)
    try:
        planned = reading(client, second_reading=second.result, confirm_client=check_client).run()
        # Without its database a query looks invalid and two readings look different. Neither was found out.
        down = answers.unavailable or shared.unavailable
        if down is not None and planned.status != "ok" and planned.clarify_code != "planner_refusal":
            raise down
        return planned
    finally:
        # The first reading may end without asking for the second (a refusal, an error):
        # cancel it if it has not started, otherwise let it finish unobserved.
        second.cancel()
        pool.shutdown(wait=False)


_INVALID = "Could not produce a valid query. Please rephrase or narrow the question."


@dataclass
class _Draft:
    """One reply of the model, once it is a query that passed the kernel."""

    sql: str
    compiled: CompiledQuery
    width: int | None
    """How many columns the model wrote, before the kernel added what it ranks by. None when unknown."""
    certified_id: str | None = None


@dataclass
class _Reading:
    """One reading of the question: the model asked, its query checked, repaired and compared.

    When both readings choose the same certified answer, the choice itself is unchecked, so
    `confirm_client` writes a third reading that cannot route, shown the approved query as
    `example`; it must reach the same answer.
    """

    question: str
    catalog: Catalog
    client: LLMClient
    max_repairs: int
    row_filters: Sequence[Filter]
    prompt_catalog: Catalog | None
    relevant_tables: Sequence[str]
    value_probe: ValueProbe | None
    answer_probe: ValueProbe | None
    second_reading: Callable[[], PlannerResult] | None = None
    """Returns the independent reading to compare with."""
    confirm_client: LLMClient | None = None
    example: CertifiedQuery | None = None
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    raw_responses: list[str] = field(default_factory=list)

    def result(self, status: Literal["ok", "clarify"], **more: Any) -> PlannerResult:
        return PlannerResult(
            status=status, question=self.question, attempts=self.attempts, raw_responses=self.raw_responses, **more
        )

    def refusal(self, code: ClarifyCode, message: str, **more: Any) -> PlannerResult:
        return self.result("clarify", errors=self.errors, clarify_code=code, clarify_message=message, **more)

    def answer(self, draft: _Draft, fingerprint: str | None) -> PlannerResult:
        return self.result(
            "ok",
            compiled=draft.compiled,
            source_sql=draft.sql,
            gate_fingerprints=(fingerprint,) if fingerprint is not None else (),
            certified_id=draft.certified_id,
        )

    def run(self) -> PlannerResult:
        """Ask, check, and give the model its errors back `max_repairs` times."""
        shown = self.prompt_catalog or self.catalog
        messages = [
            {"role": "system", "content": sql_system_prompt(self.catalog.sql_dialect)},
            {"role": "user", "content": build_sql_prompt(self.question, shown, self.relevant_tables, self.example)},
        ]
        value_checked = False
        while self.attempts <= self.max_repairs:
            self.attempts += 1
            raw = self.client.complete(messages)
            self.raw_responses.append(raw)
            try:
                data = _parse(raw)
                if data.get("cannot_answer"):
                    reason = str(data.get("reason") or "The planner declined to answer.")
                    return self.refusal("planner_refusal", reason, refused=True, refused_by_model=True)
                draft = self.draft(data)
                last = value_checked or self.attempts > self.max_repairs
                if (refused := self.check_values(draft, last)) is not None:
                    return refused
                return self.compared(draft)
            except SqlValidationFailed as exc:
                batch = [f"{e.code}: {e.message}" for e in exc.errors]
            except _NoStoredValue as exc:
                value_checked, batch = True, exc.messages
            except (json.JSONDecodeError, KeyError, ValueError) as exc:
                batch = [f"output: {exc}"]
            self.errors.extend(batch)
            wrong = "\n".join(f"- {e}" for e in batch)
            again = 'Return only the corrected JSON object ({"sql": ...} or cannot_answer).'
            messages += [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f"The query was rejected:\n{wrong}\n{again}"},
            ]
        return self.refusal("validation_failed", _INVALID)

    def draft(self, data: dict) -> _Draft:
        """The query of one reply, with the kernel's rewrites, or SqlValidationFailed with all that is wrong."""
        catalog, filters = self.catalog, self.row_filters
        if certified_id := data.get("certified"):
            # An approved query runs as approved: no rewriting of its SQL.
            approved = {c.id: c.sql for c in catalog.certified}
            if certified_id not in approved:
                raise ValueError(f"no certified answer has id {certified_id!r}")
            sql = approved[certified_id]
            return _Draft(sql, validate_sql(sql, catalog, row_filters=filters).compiled, None, str(certified_id))
        sql, wrong, used = with_metrics(str(data["sql"]), catalog)
        wrong += [
            sql_error("sql.metric", f"the question asks for {name!r}: write {' or '.join(f'METRIC({i})' for i in ids)}")
            for name, ids in named_metrics(self.question, catalog).items()
            if not used.intersection(ids)
        ]
        try:
            validate_sql(sql, catalog, row_filters=filters)  # policy errors before any lookup
        except SqlValidationFailed as exc:
            wrong += [e for e in exc.errors if e not in wrong]
        wrong += period_errors(sql, catalog)
        if wrong:  # all of it at once: there is one repair
            raise SqlValidationFailed(wrong)
        width = _model_width(sql, catalog.sql_dialect)
        for rewrite in (case_insensitive_like, show_ranking_measure, nulls_last):
            sql = rewrite(sql, catalog)
        if self.value_probe is not None:
            sql = ground_literals(sql, catalog, self.value_probe, row_filters=filters)
        # After grounding, which rewrites every equal literal and would turn 'n/a' into a stored 'N/A'.
        sql = missing_as_null(sql, catalog)
        return _Draft(sql, validate_sql(sql, catalog, row_filters=filters).compiled, width)

    def check_values(self, draft: _Draft, last: bool) -> PlannerResult | None:
        """Refuse a query that filters on a value no row has, or on the first try tell the model."""
        probe, catalog, filters = self.value_probe, self.catalog, self.row_filters
        if probe is None or draft.certified_id:
            return None
        missing = unmatched_literals(draft.sql, catalog, probe, row_filters=filters)
        unmet = unmatched_filters(draft.sql, catalog, probe, row_filters=filters)
        if not (missing or unmet):
            return None
        if last:
            said = [_no_stored_value(*m, similar_stored(*m, catalog, probe, row_filters=filters)) for m in missing]
            said += [f"No row has {_filter_text(*f)}, so I won't answer with a guess." for f in unmet]
            return self.refusal("no_stored_value", " ".join(said), refused=True, blocked=draft.compiled)
        check = "Check the column, the spelling and how values are coded."
        told = []
        for m in missing:
            others = stored_elsewhere(*m, catalog, probe, row_filters=filters)
            stored = "".join(f" It is stored in {m[0]}.{other}." for other in others)
            told.append(f"value: no stored {m[0]}.{m[1]} equals {m[2]!r}.{stored} {check}")
        raise _NoStoredValue(told + [f"value: no row has {_filter_text(*f)}. {check}" for f in unmet])

    def compared(self, draft: _Draft) -> PlannerResult:
        """The draft as the answer, when the independent reading reaches it too."""
        if self.answer_probe is None:
            return self.answer(draft, None)
        # Each reading runs once: its fingerprint is both the comparison and the evidence.
        # A query the database rejects is refused as invalid, not repaired: on BIRD dev
        # both readings repaired the same error the same way and agreed on wrong
        # answers (26 right, 63 wrong of 89 released), so the repair defeats the gate.
        fingerprint = _probe_fingerprint(self.answer_probe, draft.compiled, draft.width)
        if fingerprint is None:
            return self.result(
                "clarify",
                errors=[*self.errors, "execution: the database rejected the query"],
                clarify_message=_INVALID,
                clarify_code="validation_failed",
            )
        if self.second_reading is None:
            return self.answer(draft, fingerprint)
        second = self.second_reading()
        # The same query, whatever it names its tables and columns, is the same answer:
        # a capped, unordered result may come back as a different sample of rows, which
        # is not a disagreement (Spider dev: 1,504 dates, two names for one sum).
        same = _same_query(second.compiled, draft.compiled, self.catalog.sql_dialect)
        if draft.certified_id and second.certified_id == draft.certified_id and self.confirm_client is not None:
            second, same = self.confirmed_route(draft, fingerprint, self.confirm_client, self.answer_probe)
        served = _agreed(self.answer_probe, draft, second, fingerprint, same, self.catalog, self.row_filters)
        if served == "second":
            return replace(
                second, question=self.question, attempts=self.attempts, errors=self.errors,
                raw_responses=self.raw_responses, from_second_reading=True,
            )  # fmt: skip
        if served == "first":
            return self.answer(draft, fingerprint)
        message, differ_on = _disagreement(draft.sql, second.source_sql, self.catalog)
        return self.refusal(
            "unstable_answer",
            message,
            refused=True,
            readings_differ_on=differ_on,
            blocked=draft.compiled,
            second_blocked=second.compiled,
            source_sql=draft.sql,
            second_source_sql=second.source_sql,
        )

    def confirmed_route(
        self, draft: _Draft, fingerprint: str, client: LLMClient, probe: ValueProbe
    ) -> tuple[PlannerResult, bool]:
        """A reading that cannot route, shown the approved query, and whether it reaches its answer.

        Both readings chose this certified answer, so nothing checked that it answers this question:
        on KaggleDBQA dev, "Which state has the most wildfires?" took the year's.
        """
        catalog, dialect = self.catalog, self.catalog.sql_dialect
        uncertified: dict[str, Any] = {"certified": []}
        second = replace(
            self,
            catalog=catalog.model_copy(update=uncertified),
            client=client,
            prompt_catalog=(self.prompt_catalog or catalog).model_copy(update=uncertified),
            second_reading=None,
            confirm_client=None,
            example=next(c for c in catalog.certified if c.id == draft.certified_id),
            attempts=0,
            errors=[],
            raw_responses=[],
        ).run()
        same = _same_query(second.compiled, draft.compiled, dialect)
        draft.width = width = _model_width(draft.sql, dialect)  # a measure the kernel adds is not the answer
        if same or not width or second.compiled is None:
            return second, same
        # Its last reply is the query it ran, so it parses.
        shown = _model_width(str(_parse(second.raw_responses[-1]).get("sql")), dialect)
        if shown and shown < width:
            # It shows fewer columns than the approved query (the first names, not the first names
            # and ages): the route holds when the approved answer, cut to those leading columns, has
            # the same distinct rows.
            return second, _probe_fingerprint(probe, draft.compiled, shown, True) == (
                _probe_fingerprint(probe, second.compiled, shown, True)
            )
        # It may show more: the approved query is the one served.
        return second, _probe_fingerprint(probe, second.compiled, width) == fingerprint


def _agreed(
    probe: ValueProbe,
    draft: _Draft,
    second: PlannerResult,
    fingerprint: str,
    same: bool,
    catalog: Catalog,
    row_filters: Sequence[Filter],
) -> Literal["first", "second"] | None:
    """The reading to serve when both give one answer, else None. `same` says they are known to.

    The second is served when it shows what the first does and more (the template's type code the
    question names, beside its id), or the same rows with the repeats the first one's DISTINCT
    dropped, or the years the first lists side by side: nothing either reading shows is dropped.
    """
    dialect, mine, theirs = catalog.sql_dialect, draft.compiled, second.compiled
    # Not `same`, which a certified answer also has when only its rows are the same.
    if names_cross(probe, mine, theirs, dialect, same_query=_same_query(theirs, mine, dialect)):
        return None
    if same or (second.gate_fingerprints or (_probe_fingerprint(probe, theirs),))[0] == fingerprint:
        return "first"
    ways = (_shows_more, _repeats, _side_by_side)
    if any(way(probe, theirs, mine) for way in ways):
        return "second"
    # Too little to tell that way (one value), or another ranking measure: the answer shown is
    # confirmed by its first columns.
    if draft.width is not None and _probe_fingerprint(probe, theirs, draft.width) == fingerprint:
        return "first"
    if any(way(probe, mine, theirs) for way in ways) or _same_long_list(probe, mine, theirs, dialect):
        return "first"
    fuller = fuller_answer(probe, mine, theirs, catalog, row_filters=row_filters)
    if fuller is None:
        return None
    return "second" if fuller is theirs else "first"
