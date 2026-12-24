"""Grounding SQL string literals against stored values (fake probes, no database)."""

from __future__ import annotations

import pytest

from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.logical_plan import ColumnRef, Eq, LiteralValue
from secure_query.planner.sql_values import ground_literals
from tests.conftest import requires_chinook

CATALOG = sample_catalog()


def probe_returning(*values: str, seen: list[str] | None = None):
    def probe(compiled):
        if seen is not None:
            seen.append(compiled.sql)
        return [(v,) for v in values]

    return probe


def test_misspelled_literal_is_replaced_by_the_one_stored_value() -> None:
    sql = "SELECT Name FROM Genre WHERE Name = 'rock and roll'"
    out = ground_literals(sql, CATALOG, probe_returning("Rock And Roll", "Rock"))
    assert "'Rock And Roll'" in out and "'rock and roll'" not in out


def test_spacing_and_punctuation_are_ignored() -> None:
    out = ground_literals(
        "SELECT Title FROM Album WHERE Title = 'Big Ones'", CATALOG, probe_returning("BigOnes!")
    )
    assert "'BigOnes!'" in out


def test_stored_literal_is_left_alone() -> None:
    sql = "SELECT Name FROM Genre WHERE Name = 'Rock'"
    assert ground_literals(sql, CATALOG, probe_returning("Rock", "Rock And Roll")) == sql


def test_two_stored_spellings_are_ambiguous() -> None:
    sql = "SELECT Name FROM Genre WHERE Name = 'rock'"
    assert ground_literals(sql, CATALOG, probe_returning("Rock", "ROCK")) == sql


def test_a_literal_stored_as_written_in_one_column_is_not_rewritten_in_another() -> None:
    def by_column(compiled):
        return [("rock",)] if '"Composer"' in compiled.sql else [("Rock",)]

    sql = (
        "SELECT COUNT(*) FROM Track t JOIN Genre g ON t.GenreId = g.GenreId "
        "WHERE g.Name = 'rock' AND t.Composer = 'rock'"
    )
    # Grounding replaces the literal everywhere: 'Rock' would break the Composer filter.
    assert ground_literals(sql, CATALOG, by_column) == sql


def test_partial_matches_are_not_substituted() -> None:
    sql = "SELECT Name FROM Genre WHERE Name = 'Metal'"
    assert ground_literals(sql, CATALOG, probe_returning("Heavy Metal")) == sql


def test_in_lists_are_grounded() -> None:
    out = ground_literals(
        "SELECT Name FROM Genre WHERE Name IN ('jazz', 'Rock')", CATALOG, probe_returning("Jazz", "Rock")
    )
    assert "'Jazz'" in out and "'Rock'" in out


def test_failed_lookup_leaves_sql_as_written() -> None:
    def broken(_compiled):
        raise RuntimeError("warehouse down")

    sql = "SELECT Name FROM Genre WHERE Name = 'rock'"
    assert ground_literals(sql, CATALOG, broken) == sql


def test_lookup_applies_principal_row_filters() -> None:
    usa = Eq(
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    seen: list[str] = []
    ground_literals(
        "SELECT City FROM Customer WHERE City = 'boston'",
        CATALOG,
        probe_returning("Boston", seen=seen),
        row_filters=[usa],
    )
    assert seen and "'USA'" in seen[0]


def test_numeric_columns_are_not_probed() -> None:
    seen: list[str] = []
    ground_literals("SELECT Total FROM Invoice WHERE Total = 1", CATALOG, probe_returning(seen=seen))
    assert seen == []


@requires_chinook
def test_sql_planner_grounds_against_the_database() -> None:
    import json
    from functools import partial

    from secure_query.evals.accuracy import _probe
    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question
    from tests.conftest import CHINOOK_DB

    client = MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Customer WHERE Country = 'usa'"})])
    result = plan_sql_question(
        "How many customers are in the usa?", CATALOG, client, value_probe=partial(_probe, CHINOOK_DB)
    )
    assert result.status == "ok" and "'USA'" in result.compiled.sql and "'USA'" in result.source_sql


def test_like_ignores_case() -> None:
    from secure_query.planner.sql_values import case_insensitive_like

    out = case_insensitive_like("SELECT Name FROM Genre WHERE Name LIKE '%rock%'", CATALOG)
    assert "ILIKE '%rock%'" in out
    plain = "SELECT Name FROM Genre WHERE Name = 'Rock'"
    assert case_insensitive_like(plain, CATALOG) == plain


def test_a_not_like_keeps_its_not() -> None:
    """Regression: the rewrite to ILIKE dropped the NOT, so "does not contain" returned the rows that do."""
    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import case_insensitive_like, unmatched_filters

    for written in ("Name NOT LIKE '%rock%'", "NOT Name LIKE '%rock%'"):
        out = case_insensitive_like(f"SELECT Name FROM Genre WHERE {written}", CATALOG)
        assert "NOT" in validate_sql(out, CATALOG).compiled.sql and "ILIKE" in out
    # No row contains the text, so NOT LIKE keeps every row: nothing to refuse.
    for operator in ("LIKE", "ILIKE"):
        assert unmatched_filters(f"SELECT Name FROM Genre WHERE Name NOT {operator} '%zzz%'", CATALOG, lambda q: []) == []


@requires_chinook
def test_does_not_contain_returns_the_other_rows(monkeypatch) -> None:
    """End to end: the artists with the word and those without it are all the artists."""
    import json

    from secure_query.api.service import ask
    from secure_query.auth import Principal
    from secure_query.engine.runtime import runtime_config
    from secure_query.planner import MockLLMClient

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    config = runtime_config()

    def count(where: str) -> int:
        client = MockLLMClient([json.dumps({"sql": f"SELECT COUNT(*) FROM Artist {where}"})])
        out = ask("How many artists?", principal=Principal(principal_id="alice", tenant_id="chinook"),
                  config=config, catalog=config.catalog, client=client)
        assert out.status == "ok", out.clarify_message
        return out.rows[0][0]

    having, lacking = count("WHERE Name LIKE '%the%'"), count("WHERE Name NOT LIKE '%the%'")
    assert having != lacking and having + lacking == count("")


def test_unmatched_literals_names_values_no_row_has() -> None:
    from secure_query.planner.sql_values import unmatched_literals

    sql = "SELECT Name FROM Genre WHERE Name IN ('Rock', 'Polka')"
    assert unmatched_literals(sql, CATALOG, probe_returning("Rock", "Rock And Roll")) == [("Genre", "Name", "Polka")]


def test_a_column_two_tables_spell_differently_is_checked_in_each() -> None:
    """One table's column took the other's capitals: its values went unchecked, and Postgres has no such column."""
    from secure_query.kernel.catalog import Catalog, ColumnSpec, TableSpec
    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import unmatched_literals

    spelled = {"Budget": "State", "Score": "state"}
    tables = [TableSpec(name=t, columns=[ColumnSpec(name=c, dtype="str")]) for t, c in spelled.items()]
    catalog = Catalog(tenant_id="t", tables=tables)
    for table, column in spelled.items():
        sql = f"SELECT COUNT(*) FROM {table} WHERE STATE = 'VA'"
        assert f""""{column}" = 'VA'""" in validate_sql(sql, catalog).compiled.sql
        assert unmatched_literals(sql, catalog, probe_returning("Virginia")) == [(table, column, "VA")]


class RecordingClient:
    """Returns canned SQL responses and keeps every message the planner sent."""

    def __init__(self, *sql: str) -> None:
        self.responses = list(sql)
        self.sent: list[str] = []

    def complete(self, messages, response_format=None) -> str:
        import json

        self.sent += [m["content"] for m in messages]
        return json.dumps({"sql": self.responses.pop(0)})


def _plan(question: str, client: RecordingClient, *values: str):
    from secure_query.planner.sql_plan import plan_sql_question

    return plan_sql_question(question, CATALOG, client, value_probe=probe_returning(*values))


def test_missing_value_spends_the_repair_round_then_refuses() -> None:
    sql = "SELECT COUNT(*) AS n FROM Genre WHERE Name = 'Polka'"
    client = RecordingClient(sql, sql)
    result = _plan("How many genres are called Polka?", client, "Pop", "Polka Dots")
    # Kept after the repair round: the answer would rest on a guessed value, so it is refused.
    assert result.status == "clarify" and result.clarify_code == "no_stored_value"
    assert result.attempts == 2 and result.blocked is not None
    feedback = client.sent[-1]
    assert "no stored Genre.Name equals 'Polka'" in feedback
    assert "Polka Dots" not in feedback and "'Pop'" not in feedback  # the model sees no stored value
    assert "'Polka Dots'" in result.clarify_message  # the person asking does


def test_model_is_told_which_other_column_stores_its_value() -> None:
    wrong_column = "SELECT COUNT(*) AS n FROM Track WHERE Composer = 'Rock'"

    def by_column(compiled):
        return [("Rock",)] if '"Name"' in compiled.sql else [("Other",)]

    client = RecordingClient(wrong_column, "SELECT COUNT(*) AS n FROM Track WHERE Name = 'Rock'")
    from secure_query.planner.sql_plan import plan_sql_question

    result = plan_sql_question("How many rock tracks?", CATALOG, client, value_probe=by_column)
    assert "It is stored in Track.Name." in client.sent[-1]
    assert result.status == "ok" and '"Name" = \'Rock\'' in result.compiled.sql


def test_value_compared_through_lower_is_checked_too() -> None:
    from secure_query.planner.sql_values import unmatched_literals

    absent = "SELECT COUNT(*) AS n FROM Genre WHERE LOWER(Name) = 'polka'"
    assert unmatched_literals(absent, CATALOG, probe_returning("Pop")) == [("Genre", "Name", "polka")]
    present = "SELECT COUNT(*) AS n FROM Genre WHERE LOWER(TRIM(Name)) = 'rock'"
    assert unmatched_literals(present, CATALOG, probe_returning("Rock ")) == []
    assert ground_literals(present, CATALOG, probe_returning("Rock ")) == present


def test_excluding_a_value_nothing_has_is_answered() -> None:
    sql = "SELECT COUNT(*) AS n FROM Genre WHERE NOT Name IN ('Polka')"
    result = _plan("How many genres are not Polka?", RecordingClient(sql), "Pop", "Rock")
    assert result.status == "ok" and result.attempts == 1


def test_corrected_value_after_feedback_is_used() -> None:
    client = RecordingClient(
        "SELECT COUNT(*) AS n FROM Genre WHERE Name = 'Pop music'",
        "SELECT COUNT(*) AS n FROM Genre WHERE Name = 'Pop'",
    )
    result = _plan("How many pop genres are there?", client, "Pop")
    assert result.status == "ok" and "'Pop'" in result.compiled.sql


def test_ranked_answer_shows_the_number_it_was_ranked_by() -> None:
    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import show_ranking_measure

    def shown(sql: str) -> str:
        return validate_sql(show_ranking_measure(sql, CATALOG), CATALOG).compiled.sql

    top = shown(
        "SELECT ar.Name FROM Album al JOIN Artist ar ON al.ArtistId = ar.ArtistId "
        "GROUP BY ar.Name ORDER BY COUNT(*) DESC LIMIT 1"
    )
    assert 'COUNT(*) AS "count"' in top
    over = shown(
        "SELECT c.Country FROM Customer c JOIN Invoice i ON i.CustomerId = c.CustomerId "
        "GROUP BY c.Country HAVING SUM(i.Total) > 40"
    )
    assert 'SUM("i"."Total") AS "sum_total"' in over
    ratio = shown(
        "SELECT g.Name FROM Track t JOIN Genre g ON t.GenreId = g.GenreId "
        "GROUP BY g.Name ORDER BY SUM(t.Milliseconds) / COUNT(*) DESC LIMIT 3"
    )
    assert 'AS "ranked_by_milliseconds"' in ratio and ratio.count(" AS ") == 4  # one new column, not two
    databricks = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    spark = validate_sql(
        show_ranking_measure("SELECT Name FROM Genre GROUP BY Name ORDER BY COUNT(*) DESC LIMIT 1", databricks),
        databricks,
    ).compiled.sql
    assert "COUNT(*) AS `count`" in spark


def test_nulls_sort_last_on_every_engine() -> None:
    """On Databricks an ascending sort puts NULLs first: "the lowest X" would be a row with no X."""
    from secure_query.planner.sql_values import nulls_last

    databricks = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    lowest = nulls_last("SELECT Name FROM Track ORDER BY Milliseconds LIMIT 1", databricks)
    assert "ORDER BY Milliseconds NULLS LAST" in lowest
    ranked = nulls_last("SELECT Name, ROW_NUMBER() OVER (ORDER BY Bytes) AS r FROM Track", databricks)
    assert "ORDER BY Bytes NULLS LAST" in ranked
    for unchanged in (
        "SELECT Name FROM Track ORDER BY Milliseconds DESC LIMIT 1",  # NULLs are already last there
        "SELECT Name FROM Track ORDER BY Milliseconds NULLS FIRST LIMIT 1",  # asked for
    ):
        assert nulls_last(unchanged, databricks) == unchanged
    duckdb_sql = "SELECT Name FROM Track ORDER BY Milliseconds LIMIT 1"
    assert nulls_last(duckdb_sql, CATALOG) == duckdb_sql  # DuckDB sorts NULLs last already


def test_ranking_measure_leaves_other_queries_alone() -> None:
    from secure_query.planner.sql_values import show_ranking_measure

    for sql in (
        "SELECT BillingCountry, COUNT(*) FROM Invoice GROUP BY BillingCountry ORDER BY COUNT(*) DESC LIMIT 2",
        "SELECT BillingCountry, COUNT(*) AS n FROM Invoice GROUP BY BillingCountry ORDER BY n DESC",
        "SELECT Name FROM Track ORDER BY Milliseconds DESC LIMIT 1",  # not grouped: no aggregate to show
        "SELECT DISTINCT BillingCountry FROM Invoice",
        "SELECT COUNT(*) FROM Invoice",
    ):
        assert show_ranking_measure(sql, CATALOG) == sql


def _marker_db():
    """A text column of numbers that writes a missing one as 'null', '' or 'N/A'."""
    import duckdb

    from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec

    catalog = Catalog(
        tenant_id="markers",
        tables=[
            TableSpec(
                name="station",
                columns=[ColumnSpec(name="station_id", dtype="int"), ColumnSpec(name="name", dtype="str")],
            ),
            TableSpec(
                name="reading",
                columns=[
                    ColumnSpec(name="station_ref", dtype="str"),
                    ColumnSpec(name="level", dtype="str"),
                    ColumnSpec(name="count_text", dtype="str"),
                    ColumnSpec(name="hour", dtype="int"),
                ],
            ),
        ],
        join_keys=[JoinKey(left_table="reading", left_column="station_ref", right_table="station", right_column="station_id")],
    )
    con = duckdb.connect()
    con.execute("CREATE TABLE station (station_id BIGINT, name VARCHAR)")
    con.execute("INSERT INTO station VALUES (1, 'north'), (2, 'south')")
    con.execute("CREATE TABLE reading (station_ref VARCHAR, level VARCHAR, count_text VARCHAR, hour BIGINT)")
    con.execute(
        "INSERT INTO reading VALUES ('1', '12', '1,046', 1), ('2', 'null', '3', 2), "
        "('', '', '4', 3), ('1', ' N/A ', '5', 4), ('2', '7.5', '6', 5)"
    )
    return catalog, con


def test_a_missing_value_marker_is_read_as_missing() -> None:
    import duckdb
    import pytest

    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import missing_as_null

    catalog, con = _marker_db()

    def run(sql: str):
        return con.execute(validate_sql(missing_as_null(sql, catalog), catalog).compiled.sql).fetchall()

    with pytest.raises(duckdb.ConversionException):  # as written, the first 'null' stops the query
        con.execute("SELECT AVG(CAST(level AS DOUBLE)) FROM reading").fetchall()
    assert run("SELECT AVG(CAST(level AS DOUBLE)) FROM reading") == [(9.75,)]
    assert run("SELECT COUNT(*) FROM reading r WHERE CAST(r.level AS DOUBLE) > 10") == [(1,)]
    # Text that is not a number and not a marker still fails: nothing is guessed.
    with pytest.raises(duckdb.ConversionException):
        run("SELECT SUM(CAST(count_text AS BIGINT)) FROM reading")
    # Left as written: the model's own TRY_CAST, and a cast of a column that is not text.
    for sql in ("SELECT MAX(TRY_CAST(level AS DOUBLE)) FROM reading", "SELECT AVG(CAST(hour AS DOUBLE)) FROM reading"):
        assert missing_as_null(sql, catalog) == sql


def test_a_text_key_cast_to_a_number_joins_nothing_when_it_is_not_one() -> None:
    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import missing_as_null

    catalog, con = _marker_db()
    sql = (
        "SELECT s.name, COUNT(*) FROM reading r JOIN station s ON CAST(r.station_ref AS INTEGER) = s.station_id "
        "GROUP BY s.name ORDER BY s.name"
    )
    rewritten = missing_as_null(sql, catalog)
    assert "TRY_CAST" in rewritten
    # The row whose key is '' joins nothing, as a missing key would.
    assert con.execute(validate_sql(rewritten, catalog).compiled.sql).fetchall() == [("north", 2), ("south", 2)]


@pytest.mark.parametrize(
    "condition",
    [
        "CAST(r.count_text AS DOUBLE) = 1",  # a filter
        "CAST(r.count_text AS DOUBLE) = s.station_id",  # no key cast: the validator takes it for no key
        "CAST(r.count_text AS INTEGER) = r.hour",  # two columns of one table
    ],
)
def test_a_join_on_that_is_not_the_key_still_fails_on_text_that_is_not_a_number(condition: str) -> None:
    import duckdb

    from secure_query.kernel.sql_validate import validate_sql
    from secure_query.planner.sql_values import missing_as_null

    catalog, con = _marker_db()
    sql = (
        "SELECT s.name, r.hour FROM reading r JOIN station s "
        f"ON r.station_ref = CAST(s.station_id AS VARCHAR) AND {condition}"
    )
    rewritten = missing_as_null(sql, catalog)
    # The key comparison is untouched (its cast reads a number), the condition reads markers only:
    # '1,046' is not a number, so the query fails, and no row is dropped in silence.
    assert "TRY_CAST" not in rewritten and "LOWER(TRIM(CAST(r.count_text AS TEXT)))" in rewritten
    with pytest.raises(duckdb.ConversionException):
        con.execute(validate_sql(rewritten, catalog).compiled.sql).fetchall()


def test_a_column_catalogued_as_text_but_stored_as_a_time_still_runs() -> None:
    import duckdb

    from secure_query.kernel.catalog import Catalog, ColumnSpec, TableSpec
    from secure_query.planner.sql_values import missing_as_null

    # A catalog builder writes a type it does not know (TIME, TIMESTAMPTZ) as text.
    catalog = Catalog(
        tenant_id="times",
        tables=[TableSpec(name="shift", columns=[ColumnSpec(name="starts", dtype="str"), ColumnSpec(name="taken", dtype="str")])],
    )
    con = duckdb.connect()
    con.execute("CREATE TABLE shift (starts TIME, taken TIMESTAMPTZ)")
    con.execute("INSERT INTO shift VALUES ('09:30:00', '2026-01-02 10:00:00+00'), ('08:00:00', '2026-01-03 10:00:00+00')")
    for sql in (
        "SELECT MIN(CAST(starts AS TIME)) FROM shift",
        "SELECT CAST(taken AS DATE) AS day, COUNT(*) FROM shift GROUP BY 1 ORDER BY 1",
    ):
        assert con.execute(missing_as_null(sql, catalog)).fetchall() == con.execute(sql).fetchall()


def test_grounding_leaves_the_missing_value_markers_alone() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    catalog, con = _marker_db()
    con.execute("INSERT INTO reading VALUES ('2', ' N/A ', 'N/A', 6), ('1', '9', 'N/A', 7)")
    sql = "SELECT AVG(CAST(r.level AS DOUBLE)) AS a FROM reading r WHERE r.count_text = 'n/a'"
    result = plan_sql_question(
        "Average level where the count is n/a?",
        catalog,
        MockLLMClient([json.dumps({"sql": sql})]),
        value_probe=lambda compiled: con.execute(compiled.sql).fetchall(),
    )
    # 'n/a' is grounded to the stored 'N/A' in the filter, and the marker list keeps 'n/a'.
    assert result.status == "ok" and "= 'N/A'" in result.compiled.sql and "WHEN 'n/a'" in result.compiled.sql
    assert con.execute(result.compiled.sql).fetchall() == [(9.0,)]


def _rows_unless(*absent: str):
    """A probe whose lookups find a row unless the query holds one of `absent`."""

    def probe(compiled):
        return [] if any(a in compiled.sql for a in absent) else [("x",)]

    return probe


def test_a_pattern_or_a_number_no_row_meets_is_reported() -> None:
    from secure_query.planner.sql_values import unmatched_filters

    sql = "SELECT Name FROM Track WHERE Composer LIKE '%Fairfax County%' AND Milliseconds = 2017 AND Name LIKE '%a%'"
    probe = _rows_unless("'%Fairfax County%'", "= 2017")
    assert unmatched_filters(sql, CATALOG, probe) == [
        ("Track", "Composer", "LIKE", "%Fairfax County%"),
        ("Track", "Milliseconds", "=", "2017"),
    ]


@pytest.mark.parametrize(
    "where",
    [
        "Composer LIKE '%Nobody%' OR Name LIKE '%a%'",  # the other side may hold rows
        "NOT Composer LIKE '%Nobody%'",
        "TrackId IN (SELECT TrackId FROM Track WHERE Milliseconds = 7) OR GenreId = 1",
        "NOT EXISTS (SELECT 1 FROM Track AS t WHERE t.Milliseconds = 7)",
    ],
)
def test_a_value_nothing_has_that_empties_nothing_is_not_reported(where: str) -> None:
    from secure_query.planner.sql_values import unmatched_filters

    probe = _rows_unless("'%Nobody%'", "= 7")
    assert unmatched_filters(f"SELECT Name FROM Track WHERE {where}", CATALOG, probe) == []
    in_case = "SELECT SUM(CASE WHEN Milliseconds = 7 THEN 1 ELSE 0 END) AS n FROM Track"
    assert unmatched_filters(in_case, CATALOG, probe) == []
    union = "SELECT Name FROM Track WHERE Milliseconds = 7 UNION SELECT Name FROM Track WHERE GenreId = 1"
    assert unmatched_filters(union, CATALOG, probe) == []


def test_a_pattern_no_row_matches_spends_the_repair_round_then_refuses() -> None:
    from secure_query.planner.sql_plan import plan_sql_question

    sql = "SELECT COUNT(*) AS n FROM Track WHERE Composer LIKE '%Fairfax County%'"
    client = RecordingClient(sql, sql)
    result = plan_sql_question("How many tracks did Fairfax County write?", CATALOG, client,
                               value_probe=_rows_unless("'%Fairfax County%'"))
    assert result.status == "clarify" and result.clarify_code == "no_stored_value" and result.attempts == 2
    assert "no row has Track.Composer ILIKE '%Fairfax County%'" in client.sent[-1]
    assert "No row has Track.Composer ILIKE '%Fairfax County%'" in result.clarify_message


def test_a_number_no_row_holds_is_corrected_after_the_repair_round() -> None:
    from secure_query.planner.sql_plan import plan_sql_question

    client = RecordingClient(
        "SELECT COUNT(*) AS n FROM Track WHERE Milliseconds = 2017",
        "SELECT COUNT(*) AS n FROM Track WHERE Milliseconds = 17",
    )
    result = plan_sql_question("How many tracks last 17 ms?", CATALOG, client, value_probe=_rows_unless("= 2017"))
    assert "no row has Track.Milliseconds = 2017" in client.sent[-1]
    assert result.status == "ok" and "= 17" in result.compiled.sql
