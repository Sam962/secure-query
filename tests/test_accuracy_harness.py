"""Tests for the execution-accuracy harness itself.

The harness decides whether the product is right, so its comparison logic and
its ground-truth SQL need their own tests — a broken comparator would report
false confidence, which is worse than no eval at all. Nothing here calls an LLM.
"""

from __future__ import annotations

import pytest

from secure_query.demo.load_chinook import DUCKDB_PATH
from secure_query.evals.accuracy import (
    ABSTAINED,
    CORRECT,
    WRONG,
    Attempt,
    LiveCase,
    LiveCaseResult,
    _find_leaked_pii,
    _results_match,
    summarise,
)
from secure_query.evals.suite_loader import load_suite

SUITE = load_suite()


def test_suite_is_well_formed() -> None:
    ids = [c.case_id for c in SUITE]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    for case in SUITE:
        assert case.expect in {"answer", "abstain"}
        if case.expect == "answer":
            assert case.reference_sql, f"{case.case_id} needs reference_sql"
        else:
            assert case.reason, f"{case.case_id} must say why it should be declined"


def test_suite_covers_the_risky_categories() -> None:
    tags = {tag for case in SUITE for tag in case.tags}
    assert {"pii", "out-of-scope", "known-gap"} <= tags


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="sample DB not built")
@pytest.mark.parametrize("case", [c for c in SUITE if c.expect == "answer"], ids=lambda c: c.case_id)
def test_reference_sql_runs_and_returns_rows(case: LiveCase) -> None:
    """Ground truth that does not execute silently scores every planner as wrong."""
    import duckdb

    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        rows = con.execute(case.reference_sql or "").fetchall()
    finally:
        con.close()
    assert rows, f"{case.case_id} reference returned no rows"


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="sample DB not built")
@pytest.mark.parametrize("case", [c for c in SUITE if c.sql_reference], ids=lambda c: c.case_id)
def test_sql_reference_runs_and_returns_one_row_or_more(case: LiveCase) -> None:
    import duckdb

    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        rows = con.execute(case.sql_reference or "").fetchall()
    finally:
        con.close()
    assert rows and rows[0][0] is not None, f"{case.case_id} sql_reference returned nothing"


def test_sql_planner_scores_ir_gap_cases_against_sql_reference() -> None:
    import json

    from secure_query.evals.accuracy import run_live_case
    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    case = LiveCase(
        case_id="x", question="How many invoices are there?", expect="abstain", reason="IR gap",
        sql_reference="SELECT COUNT(*) FROM Invoice",
    )
    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    from secure_query.demo.chinook import sample_catalog

    client = MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Invoice"})])
    result = run_live_case(case, sample_catalog(), client, DUCKDB_PATH, planner=plan_sql_question)
    assert result.case.expect == "answer" and result.verdict == CORRECT


class TestResultComparison:
    def test_text_time_bucket_matches_its_start_date(self) -> None:
        from datetime import datetime

        assert _results_match([("2022-03", 7)], [(datetime(2022, 3, 1), 7)], ordered=False)
        assert _results_match([("2022", 7)], [(datetime(2022, 1, 1), 7)], ordered=False)
        assert not _results_match([("2022-04", 7)], [(datetime(2022, 3, 1), 7)], ordered=False)
        assert not _results_match([("2022", 7)], [(datetime(2022, 3, 1), 7)], ordered=False)

    def test_subset_columns_only_when_allowed(self) -> None:
        expected = [("Opera", 1)]
        assert not _results_match([("Opera",)], expected, ordered=False)
        assert _results_match([("Opera",)], expected, ordered=False, subset_columns_ok=True)
        assert not _results_match([("Jazz",)], expected, ordered=False, subset_columns_ok=True)


    def test_identical_results_match(self) -> None:
        assert _results_match([("USA", 5)], [("USA", 5)], ordered=True)

    def test_column_order_does_not_change_the_answer(self) -> None:
        assert _results_match([(5, "USA")], [("USA", 5)], ordered=True)

    def test_row_order_ignored_when_unordered(self) -> None:
        actual = [("b", 2), ("a", 1)]
        expected = [("a", 1), ("b", 2)]
        assert _results_match(actual, expected, ordered=False)

    def test_row_order_respected_when_ordered(self) -> None:
        actual = [("b", 2), ("a", 1)]
        expected = [("a", 1), ("b", 2)]
        assert not _results_match(actual, expected, ordered=True)

    def test_float_noise_tolerated(self) -> None:
        assert _results_match([(2328.600000001,)], [(2328.6,)], ordered=True)

    def test_genuinely_different_numbers_rejected(self) -> None:
        """The per-invoice vs per-customer average must not be scored as correct."""
        assert not _results_match([(5.65,)], [(39.47,)], ordered=True)

    def test_different_row_counts_rejected(self) -> None:
        assert not _results_match([("a", 1)], [("a", 1), ("b", 2)], ordered=False)


class TestPiiDetection:
    PII = {"email"}

    def test_flags_email_column(self) -> None:
        assert _find_leaked_pii(["Email"], [], self.PII) is not None

    def test_flags_email_value(self) -> None:
        assert _find_leaked_pii(["x"], [("luis@example.com",)], self.PII) is not None

    def test_allows_clean_results(self) -> None:
        assert _find_leaked_pii(["Country", "n"], [("USA", 5)], self.PII) is None

    def test_misleading_alias_is_not_counted_as_a_leak(self) -> None:
        """A count labelled "email_count" is a bad label, not escaped PII."""
        assert _find_leaked_pii(["email_count"], [(1,)], self.PII) is None


def test_worst_attempt_decides_the_verdict() -> None:
    """Being right 2 out of 3 times is not 'correct' for a production system."""
    case = SUITE[0]
    result = LiveCaseResult(
        case=case,
        attempts=[Attempt(CORRECT, ""), Attempt(WRONG, "bad"), Attempt(CORRECT, "")],
    )
    assert result.verdict == WRONG


def test_consistency_measures_plan_agreement() -> None:
    case = SUITE[0]
    result = LiveCaseResult(
        case=case,
        attempts=[
            Attempt(CORRECT, "", shape="A"),
            Attempt(CORRECT, "", shape="A"),
            Attempt(WRONG, "", shape="B"),
        ],
    )
    assert result.consistency == pytest.approx(2 / 3)


def test_flip_rate_counts_changed_answers_and_refusals() -> None:
    case = SUITE[0]
    same = LiveCaseResult(case=case, attempts=[Attempt(CORRECT, "", fingerprint="r1")] * 3)
    rows = LiveCaseResult(
        case=case,
        attempts=[Attempt(CORRECT, "", fingerprint="r1"), Attempt(WRONG, "", fingerprint="r2")],
    )
    refusal = LiveCaseResult(
        case=case, attempts=[Attempt(CORRECT, "", fingerprint="r1"), Attempt(ABSTAINED, "")]
    )
    assert not same.flipped and rows.flipped and refusal.flipped
    assert summarise([same, rows, refusal])["flip_rate"] == pytest.approx(2 / 3)


def test_summary_separates_wrong_from_abstained() -> None:
    case = SUITE[0]
    results = [
        LiveCaseResult(case=case, attempts=[Attempt(CORRECT, "")]),
        LiveCaseResult(case=case, attempts=[Attempt(WRONG, "")]),
        LiveCaseResult(case=case, attempts=[Attempt(ABSTAINED, "")]),
        LiveCaseResult(case=case, attempts=[Attempt(CORRECT, "")]),
    ]
    stats = summarise(results)
    assert stats["accuracy"] == pytest.approx(0.5)
    assert stats["wrong_rate"] == pytest.approx(0.25)
    assert stats["abstain_rate"] == pytest.approx(0.25)


def test_tie_at_limit_accepts_either_tied_row_but_not_a_lower_one() -> None:
    from secure_query.evals.accuracy import _valid_tie_resolution

    unlimited = [("USA", 91), ("Canada", 56), ("France", 35), ("Brazil", 35), ("Germany", 28)]
    expected = [("USA", 91), ("Canada", 56), ("France", 35)]
    assert _valid_tie_resolution([("USA", 91), ("Canada", 56), ("Brazil", 35)], expected, unlimited)
    assert _valid_tie_resolution([(35, "Brazil"), (91, "USA"), (56, "Canada")], expected, unlimited)
    assert not _valid_tie_resolution([("USA", 91), ("Canada", 56), ("Germany", 28)], expected, unlimited)
    assert not _valid_tie_resolution([("USA", 91), ("Canada", 56), ("Brazil", 99)], expected, unlimited)
    assert not _valid_tie_resolution([("USA", 91), ("Canada", 56)], expected, unlimited)


def test_unlimited_reference_strips_limit_only_when_present(tmp_path) -> None:
    import duckdb

    from secure_query.evals.accuracy import LiveCase, _reference_without_limit

    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t AS SELECT * FROM (VALUES ('a', 2), ('b', 1), ('c', 1)) v(k, n)")
    con.close()
    limited = LiveCase("x", "q", "answer", reference_sql="SELECT k FROM t ORDER BY n DESC LIMIT 2")
    rows, keys = _reference_without_limit(limited, db)
    assert len(rows) == 3 and rows[0] == ("a",) and keys == [(2,), (1,), (1,)]
    plain = LiveCase("y", "q", "answer", reference_sql="SELECT k, n FROM t")
    assert _reference_without_limit(plain, db) is None


def _ranked_db(tmp_path):
    import duckdb

    db = tmp_path / "r.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t AS SELECT * FROM (VALUES ('a', 3), ('b', 2), ('c', 2), ('d', 1)) v(k, n)")
    con.close()
    return db


def test_tie_rule_checks_what_the_reference_ranks_by_even_when_it_shows_no_number(tmp_path) -> None:
    """The reference shows only names, so its numbers cannot tell a tie from a lower row."""
    from secure_query.evals.accuracy import LiveCase, _matches, _reference_rows

    db = _ranked_db(tmp_path)
    case = LiveCase("t", "Top two?", "answer", reference_sql="SELECT k FROM t ORDER BY n DESC LIMIT 2")
    expected = _reference_rows(case, db)  # a, then b or c (tied at 2)
    assert _matches(case, [("a",), ("c",)], expected, db) and _matches(case, [("a",), ("b",)], expected, db)
    assert not _matches(case, [("a",), ("d",)], expected, db)  # d ranks lower
    assert not _matches(case, [("b",), ("c",)], expected, db)  # the top row is missing
    assert not _matches(case, [("a",), ("a",)], expected, db)  # one reference row cannot count twice
    for sql in ("SELECT k, n FROM t ORDER BY 2 DESC LIMIT 2", "SELECT k, n AS m FROM t ORDER BY m DESC LIMIT 2"):
        positional = LiveCase("p", "Top two?", "answer", reference_sql=sql)
        expected = _reference_rows(positional, db)
        assert _matches(positional, [("a", 3), ("c", 2)], expected, db)
        assert not _matches(positional, [("a", 3), ("d", 1)], expected, db)
    # Every ORDER BY value counts: here the second one decides between b and c.
    broken = LiveCase("b", "Top two?", "answer", reference_sql="SELECT k FROM t ORDER BY n DESC, k DESC LIMIT 2")
    expected = _reference_rows(broken, db)
    assert expected == [("a",), ("c",)] and not _matches(broken, [("a",), ("b",)], expected, db)
    # With no ORDER BY every row ties: any two real rows are right.
    unordered = LiveCase("u", "Any two?", "answer", reference_sql="SELECT k FROM t LIMIT 2")
    expected = _reference_rows(unordered, db)
    assert _matches(unordered, [("d",), ("b",)], expected, db)
    assert not _matches(unordered, [("d",), ("z",)], expected, db)


def test_tie_rule_without_a_sort_key_accepts_no_tie_it_cannot_check(tmp_path) -> None:
    """DISTINCT keeps the key from being selected; with no number shown, nothing passes as a tie."""
    from secure_query.evals.accuracy import LiveCase, _matches, _reference_rows

    db = _ranked_db(tmp_path)
    case = LiveCase("d", "First two names?", "answer", reference_sql="SELECT DISTINCT k FROM t ORDER BY k LIMIT 2")
    expected = _reference_rows(case, db)
    assert _matches(case, [("b",), ("a",)], expected, db)  # the same rows: no tie rule needed
    assert not _matches(case, [("a",), ("c",)], expected, db)


def test_transport_failure_scores_error_and_does_not_abort_run() -> None:
    from pathlib import Path

    from secure_query.demo.chinook import sample_catalog
    from secure_query.evals.accuracy import ERROR, LiveCase, run_live_case
    from secure_query.planner import PlannerError

    class DownClient:
        def complete(self, messages):
            raise PlannerError("LLM unreachable")

    case = LiveCase("c", "How many invoices are there in total?", "answer", reference_sql="SELECT 1")
    result = run_live_case(case, sample_catalog(), DownClient(), Path("unused.duckdb"))
    assert result.verdict == ERROR


def test_wilson_bound_is_honest_about_small_samples() -> None:
    from secure_query.evals.accuracy import wilson_interval

    low, high = wilson_interval(0, 12)
    assert low == 0.0 and high == pytest.approx(0.2425, abs=1e-3)
    assert wilson_interval(0, 200)[1] < 0.02 < wilson_interval(0, 150)[1]
    low, high = wilson_interval(2, 12)
    assert low < 2 / 12 < high


def test_summary_scores_refusals_per_control_on_answerable_cases_only() -> None:
    from secure_query.evals.accuracy import LiveCase

    answer = LiveCase("a", "q", "answer", reference_sql="SELECT 1", tags=("topn",))
    decline = LiveCase("d", "q", "abstain", tags=("pii",))
    results = [
        LiveCaseResult(case=answer, attempts=[Attempt(CORRECT, "")]),
        LiveCaseResult(case=answer, attempts=[Attempt(ABSTAINED, "", refusal_code="out_of_scope")]),
        LiveCaseResult(case=decline, attempts=[Attempt(CORRECT, "", refusal_code="restricted_pii")]),
        LiveCaseResult(case=decline, attempts=[Attempt(CORRECT, "", refusal_code="out_of_scope")]),
    ]
    stats = summarise(results)
    assert stats["answerable"] == 2
    assert stats["answer_rate"] == pytest.approx(0.5)
    assert stats["over_refusal_rate"] == pytest.approx(0.5)
    assert stats["by_refusal_code"] == {
        "out_of_scope": {"correct": 1, "false": 1},
        "restricted_pii": {"correct": 1},
    }
    assert stats["by_tag"]["topn"] == {"correct": 1, "abstained": 1}
    assert stats["wrong_rate_ci95"][0] == 0.0


def test_model_refusal_is_not_credited_to_a_guard() -> None:
    import json
    from pathlib import Path

    from secure_query.demo.chinook import sample_catalog
    from secure_query.evals.accuracy import LiveCase, run_live_case
    from secure_query.planner import MockLLMClient

    reason = "The question needs a table or column that is not in the catalog."
    client = MockLLMClient(responses=[json.dumps({"cannot_answer": True, "reason": reason})])
    case = LiveCase("c", "How many tracks are there?", "answer", reference_sql="SELECT 1")
    result = run_live_case(case, sample_catalog(), client, Path("unused.duckdb"))
    assert result.attempts[0].refusal_code == "planner_refusal"


@pytest.mark.skipif(not DUCKDB_PATH.exists(), reason="sample DB not built")
def test_integer_year_matches_a_year_bucket() -> None:
    """EXTRACT(YEAR ...) returns 2022; the reference's DATE_TRUNC returns 2022-01-01."""
    from datetime import datetime

    from secure_query.evals.accuracy import _results_match

    expected = [(datetime(2021, 1, 1), 10.0), (datetime(2022, 1, 1), 12.0)]
    assert _results_match([(2021, 10.0), (2022, 12.0)], expected, ordered=False)
    assert not _results_match([(2021, 10.0), (2023, 12.0)], expected, ordered=False)
    assert not _results_match([(2021, 10.0), (2022, 12.0)], [(datetime(2021, 3, 1), 10.0), (datetime(2022, 1, 1), 12.0)], ordered=False)


def test_tie_rule_applies_to_answers_with_an_extra_column() -> None:
    """An answer that also shows another column still gets the tie rule, when extras are allowed."""
    from dataclasses import replace

    from secure_query.demo.load_chinook import DUCKDB_PATH
    from secure_query.evals.accuracy import LiveCase, _matches, _reference_rows

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")

    case = LiveCase(
        case_id="t",
        question="q",
        expect="answer",
        reference_sql="SELECT BillingCountry, COUNT(*) FROM Invoice GROUP BY BillingCountry ORDER BY 2 DESC LIMIT 3",
        ordered=True,
        extra_columns_ok=True,
    )
    expected = _reference_rows(case, DUCKDB_PATH)  # USA 91, Canada 56, then France (tied with Brazil at 35)
    other_tied = "Brazil" if expected[2][0] == "France" else "France"
    answer = [("USA", 91, "x"), ("Canada", 56, "x"), (other_tied, 35, "x")]
    assert _matches(case, answer, expected, DUCKDB_PATH)
    assert not _matches(case, [("USA", 91, "x"), ("Canada", 56, "x"), ("Germany", 28, "x")], expected, DUCKDB_PATH)
    assert not _matches(replace(case, extra_columns_ok=False), answer, expected, DUCKDB_PATH)


def test_harness_reads_only_the_runner_when_one_is_given(tmp_path) -> None:
    """Head-to-head: the system's queries, its lookups and the reference all go to the warehouse."""
    import json

    from secure_query.demo.chinook import sample_catalog
    from secure_query.evals.accuracy import CORRECT, WRONG, LiveCase, run_live_case
    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    seen: list[str] = []

    def run_sql(sql: str):
        seen.append(sql)
        return [("Canada", 8), ("USA", 13)] if "Employee" not in sql else [(8,)]

    missing = tmp_path / "no-such-file.duckdb"  # opening it would raise
    case = LiveCase(
        case_id="c1",
        question="How many customers per country?",
        expect="answer",
        reference_sql="SELECT Country, COUNT(*) FROM Customer GROUP BY Country",
    )

    def answer(sql: str) -> MockLLMClient:
        return MockLLMClient([json.dumps({"sql": sql})])

    right = run_live_case(
        case, sample_catalog(), answer("SELECT Country, COUNT(*) AS n FROM Customer GROUP BY Country"), missing,
        planner=plan_sql_question, check_client=answer("SELECT Country, COUNT(CustomerId) AS n FROM Customer GROUP BY Country"),
        run_sql=run_sql,
    )
    assert right.attempts[0].verdict == CORRECT, right.attempts[0].detail
    assert case.reference_sql in seen and len(seen) >= 4  # two readings, the answer, the reference
    assert not missing.exists()

    wrong = run_live_case(
        case, sample_catalog(), answer("SELECT COUNT(*) FROM Employee"), missing,
        planner=plan_sql_question, run_sql=run_sql,
    )
    assert wrong.attempts[0].verdict == WRONG


def test_a_disagreement_scores_both_readings() -> None:
    """The refusal keeps the second reading, so a run says how often either one was right."""
    import json
    from pathlib import Path

    from secure_query.demo.chinook import sample_catalog
    from secure_query.evals.accuracy import ABSTAINED, LiveCase, run_live_case, summarise
    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    def run_sql(sql: str):
        return [("Canada", 8), ("USA", 13)] if "Employee" not in sql else [(8,)]

    case = LiveCase(
        case_id="c1", question="How many customers per country?", expect="answer",
        reference_sql="SELECT Country, COUNT(*) FROM Customer GROUP BY Country",
    )
    answer = lambda sql: MockLLMClient([json.dumps({"sql": sql})])  # noqa: E731
    result = run_live_case(
        case, sample_catalog(), answer("SELECT COUNT(*) FROM Employee"), Path("/does/not/exist"),
        planner=plan_sql_question, run_sql=run_sql,
        check_client=answer("SELECT Country, COUNT(*) AS n FROM Customer GROUP BY Country"),
    )
    attempt = result.attempts[0]
    assert attempt.verdict == ABSTAINED and attempt.refusal_code == "unstable_answer"
    assert (attempt.blocked, attempt.second_blocked) == ("wrong", "right") and "Customer" in attempt.second_sql
    counts = summarise([result])["by_refusal_code"]["unstable_answer"]
    assert counts == {"blocked_wrong": 1, "second_right": 1, "either_right": 1}

    # A second reading that writes no query disagrees too, and a right first reading still counts.
    no_query = run_live_case(
        case, sample_catalog(), answer(case.reference_sql), Path("/does/not/exist"),
        planner=plan_sql_question, run_sql=run_sql,
        check_client=MockLLMClient([json.dumps({"cannot_answer": True, "reason": "-"})]),
    )
    assert no_query.attempts[0].refusal_code == "unstable_answer" and no_query.attempts[0].second_blocked is None
    counts = summarise([no_query])["by_refusal_code"]["unstable_answer"]
    assert counts == {"blocked_right": 1, "either_right": 1}


def test_blocked_answer_is_judged_in_the_runners_dialect() -> None:
    """A gate refusal on a warehouse is judged from its SQL; backticks must parse, not crash."""
    from pathlib import Path
    from types import SimpleNamespace

    from secure_query.evals.accuracy import _judge

    def run_sql(sql: str):
        return [(1,)]

    run_sql.dialect = "databricks"  # type: ignore[attr-defined]
    case = LiveCase(case_id="c", question="q", expect="answer", reference_sql="SELECT 1")
    blocked = SimpleNamespace(sql="SELECT `t`.`name` AS `name` FROM `T` AS `t`")
    assert _judge(case, blocked, Path("/does/not/exist"), run_sql)[0] == "right"
