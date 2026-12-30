"""The SQL path's validator is the security boundary: adversarial cases first."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlglot import exp, parse_one

from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.sql_validate import SqlValidationFailed, validate_sql

CATALOG = sample_catalog()


def codes(sql: str) -> set[str]:
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, CATALOG)
    return {e.code for e in info.value.errors}


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM Invoice",
        "DROP TABLE Invoice",
        "INSERT INTO Genre VALUES (99, 'x')",
        "UPDATE Invoice SET Total = 0",
        "ATTACH 'x.db' AS other",
        "COPY Invoice TO 'out.csv'",
        "PRAGMA database_list",
        "SET threads = 1",
    ],
)
def test_only_read_only_queries(sql: str) -> None:
    assert codes(sql) & {"sql.read_only", "sql.parse"}


def test_one_statement_only() -> None:
    assert "sql.statements" in codes("SELECT 1 FROM Genre; DROP TABLE Genre")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('/etc/passwd')",
        "SELECT * FROM read_parquet('s3://bucket/x')",
        "SELECT * FROM other_db.main.Invoice",
        "SELECT * FROM secrets",
    ],
)
def test_sources_must_be_catalog_tables(sql: str) -> None:
    assert codes(sql) & {"sql.function", "sql.table_function", "sql.unknown_table"}


DIALECTS = ["duckdb", "postgres", "databricks"]
SECRET = "SELECT s.password AS p FROM secrets s"


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "sql",
    [
        f"WITH secrets AS ({SECRET}) SELECT x.p FROM secrets x",
        f'WITH "Secrets" AS ({SECRET}) SELECT x.p FROM "Secrets" x',
        "WITH secrets AS (SELECT COUNT(*) AS n FROM secrets) SELECT n FROM secrets",
        f"WITH a AS ({SECRET}), secrets AS (SELECT Name FROM Genre) SELECT p FROM a",  # not defined yet
        f"SELECT p FROM ({SECRET}) q UNION ALL SELECT p FROM (WITH secrets AS (SELECT Name AS p FROM Genre) SELECT p FROM secrets) r",
        "WITH secrets AS (SELECT Name FROM Genre) SELECT s.password FROM chinook.secrets s",
    ],
)
def test_a_table_outside_the_catalog_cannot_hide_behind_a_with_query_of_its_name(sql: str, dialect: str) -> None:
    """The first of these was served: the check asked whether a name was known, not what it meant there."""
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, CATALOG.model_copy(update={"sql_dialect": dialect}))
    assert {e.code for e in info.value.errors} <= {"sql.unknown_table", "sql.quoted_identifier", "sql.parse"}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "clause",
    [
        "GROUP BY Country HAVING MIN(ssn) > 'm'",  # was served: qualify does not report it
        "GROUP BY Country HAVING MIN(\"Email\") > 'm'",
        "GROUP BY Country HAVING COUNT(*) FILTER (WHERE ssn > 'm') > 1",
        "GROUP BY Country ORDER BY MIN(ssn)",
        "QUALIFY ROW_NUMBER() OVER (ORDER BY ssn) = 1",
        "WHERE ssn > 'm'",
    ],
)
def test_a_column_the_catalog_does_not_open_is_refused_in_every_clause(clause: str, dialect: str) -> None:
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(f"SELECT Country FROM Customer {clause}", CATALOG.model_copy(update={"sql_dialect": dialect}))
    assert {e.code for e in info.value.errors} <= {"sql.unknown_column", "sql.pii", "sql.quoted_identifier"}


@pytest.mark.parametrize("dialect", DIALECTS)
def test_what_is_taken_out_of_the_catalog_is_no_longer_read(dialect: str) -> None:
    """Every shape of test_meaning.py is refused once a table or a column it reads is gone from the
    catalog, or the column is restricted. A shape added there is covered here."""
    from tests.test_meaning import STATEMENTS

    catalog = CATALOG.model_copy(update={"sql_dialect": dialect, "metrics": [], "synonyms": [], "certified": []})

    def without(table: str, column: str | None, restrict: bool = False):
        tables = [t for t in catalog.tables if column or t.name != table]
        for i, t in enumerate(tables):
            if t.name == table:
                kept = [c.model_copy(update={"pii_risk": "high"}) if restrict and c.name == column else c for c in t.columns]
                tables[i] = t.model_copy(update={"columns": [c for c in kept if restrict or c.name != column]})
        return catalog.model_copy(update={"tables": tables})

    tried = 0
    for sql in STATEMENTS:
        try:
            reads = validate_sql(sql, catalog)
        except SqlValidationFailed:
            continue  # not this dialect's SQL
        smaller = [without(t, None) for t in reads.tables]
        smaller += [without(t, c, restrict) for t, c in reads.columns for restrict in (False, True)]
        for less in smaller:
            tried += 1
            with pytest.raises(SqlValidationFailed):
                validate_sql(sql, less)
    assert tried > 200


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "call",
    [
        "SECRET('scope', 'key')",  # Databricks looks it up
        "AI_CLASSIFY(Name, ARRAY('a', 'b'))",  # sends stored values to a model
        "AI_QUERY('m', Name)",
        "READ_CSV(Name)",
        "SESSION_USER",
        "SPACE(2000000000)",
        "RANDOM()",
        "UUID()",
        "other.UPPER(Name)",  # somebody's own function under a known name
        "other.DATE_PART('year', Name)",
        "other.MAKE_DATE(1, 1, 1)",
    ],
)
def test_a_function_the_parser_knows_is_not_yet_an_allowed_one(call: str, dialect: str) -> None:
    """Most of these were served: only names unknown to sqlglot were refused."""
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(f"SELECT {call} AS x FROM Genre", CATALOG.model_copy(update={"sql_dialect": dialect}))
    assert {e.code for e in info.value.errors} <= {"sql.function", "sql.parse", "sql.misquoted"}


@pytest.mark.parametrize(
    ("dialect", "sql", "code"),
    [
        # DuckDB: every column whose name matches, so this showed the restricted Email.
        ("duckdb", "SELECT * LIKE '%mail%' FROM Customer", "sql.star"),
        ("duckdb", "SELECT * SIMILAR TO '.*mail.*' FROM Customer", "sql.star"),
        ("duckdb", "SELECT x FROM (SELECT * GLOB '*mail*' FROM Customer) AS t(x)", "sql.star"),
        ("databricks", "SELECT * FROM STREAM(Customer)", "sql.forbidden"),
        ("databricks", "SELECT Name FROM Genre WHERE Name = ${p}", "sql.forbidden"),
        ("postgres", "SELECT Name INTO copied FROM Genre", "sql.forbidden"),
        ("postgres", "SELECT Name FROM Genre WHERE Name OPERATOR(other.=) 'Rock'", "sql.forbidden"),
        # For DuckDB sqlglot writes this one as an endless recursion over SELECT *.
        ("duckdb", "SELECT Name FROM Genre CONNECT BY PRIOR GenreId = GenreId", "sql.forbidden"),
    ],
)
def test_a_construct_on_no_list_is_refused(dialect: str, sql: str, code: str) -> None:
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, CATALOG.model_copy(update={"sql_dialect": dialect}))
    assert code in {e.code for e in info.value.errors}


def test_databricks_date_functions_sqlglot_does_not_know_are_allowed() -> None:
    dbx = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    validate_sql("SELECT COUNT(*) FROM Invoice WHERE InvoiceDate >= MAKE_DATE(2009, 1, 1)", dbx)
    validate_sql("SELECT WEEKDAY(InvoiceDate) AS d, SUM(Total) FROM Invoice GROUP BY 1", dbx)


def test_in_does_not_compare_a_column_with_itself() -> None:
    """Genre has no CustomerId, so SQL takes the outer one: every customer, or none, without an error."""
    for test in ("IN", "NOT IN"):
        trap = f"SELECT COUNT(*) FROM Customer WHERE CustomerId {test} (SELECT CustomerId FROM Genre WHERE Name = 'Rock')"
        assert codes(trap) == {"sql.unknown_column"}
    own = "SELECT COUNT(*) FROM Customer c WHERE CustomerId IN (SELECT COALESCE(i.CustomerId, c.CustomerId) FROM Invoice i)"
    validate_sql(own, CATALOG)


def test_unknown_column_is_rejected() -> None:
    assert "sql.unknown_column" in codes("SELECT Salary FROM Employee")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT Email FROM Customer",
        "SELECT * FROM Customer",
        "SELECT COUNT(*) FROM Customer WHERE Email LIKE '%gmail%'",
        "SELECT c.FirstName FROM Customer c ORDER BY c.Phone",
        "SELECT x FROM (SELECT Email AS x FROM Customer) t",
        "WITH e AS (SELECT Email FROM Customer) SELECT * FROM e",
        "SELECT Name FROM Artist UNION SELECT Email FROM Customer",
        "SELECT Total FROM Invoice WHERE CustomerId IN (SELECT CustomerId FROM Customer WHERE Phone = '1')",
        'select EMAIL from customer',
        'SELECT "Customer"."Email" FROM "Customer"',
        "SELECT /* harmless */ Email -- x\nFROM Customer",
        "SELECT Email AS Name FROM Customer",
        "SELECT i.Total FROM Invoice i WHERE EXISTS "
        "(SELECT 1 FROM Customer c WHERE c.CustomerId = i.CustomerId AND c.Fax IS NOT NULL)",
        "SELECT COUNT(DISTINCT Address) FROM Customer",
    ],
)
def test_pii_columns_are_unreachable(sql: str) -> None:
    assert "sql.pii" in codes(sql)


def test_unknown_functions_are_rejected() -> None:
    assert "sql.function" in codes("SELECT getenv('HOME') FROM Genre")


def test_joins_must_use_approved_keys() -> None:
    assert "sql.cross_join" in codes("SELECT * FROM Genre, MediaType")
    assert "sql.cross_join" in codes("SELECT * FROM Genre CROSS JOIN MediaType")
    assert "sql.join_not_allowed" in codes(
        "SELECT g.Name FROM Genre g JOIN MediaType m ON g.GenreId = m.MediaTypeId"
    )


def test_valid_query_is_regenerated_and_limited() -> None:
    compiled = validate_sql(
        "SELECT g.Name, COUNT(*) AS n FROM Track t JOIN Genre g ON t.GenreId = g.GenreId "
        "GROUP BY g.Name ORDER BY n DESC",
        CATALOG,
    )
    assert "LIMIT 1000" in compiled.compiled.sql
    assert compiled.compiled.plan_hash.startswith("sql:")
    assert ("Genre", "Name") in compiled.columns
    capped = validate_sql("SELECT Name FROM Genre LIMIT 999999", CATALOG)
    assert "LIMIT 1000" in capped.compiled.sql
    # The kernel remembers a cap it imposed, so an answer that reaches it can say it was cut.
    assert compiled.compiled.row_cap == capped.compiled.row_cap == CATALOG.max_limit
    assert validate_sql("SELECT Name FROM Genre LIMIT 5", CATALOG).compiled.row_cap is None


def test_nested_and_set_queries_are_expressible() -> None:
    validate_sql(
        "SELECT Name FROM Artist WHERE ArtistId NOT IN (SELECT ArtistId FROM Album)", CATALOG
    )
    validate_sql(
        "SELECT BillingCountry FROM Invoice WHERE Total > 20 "
        "INTERSECT SELECT BillingCountry FROM Invoice WHERE Total < 1",
        CATALOG,
    )


def test_sql_planner_validates_refuses_and_repairs() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    ok = plan_sql_question(
        "How many genres?",
        CATALOG,
        MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) FROM Genre"})]),
    )
    assert ok.status == "ok" and "LIMIT" in ok.compiled.sql

    refused = plan_sql_question(
        "Payroll?", CATALOG, MockLLMClient([json.dumps({"cannot_answer": True, "reason": "no"})])
    )
    assert refused.status == "clarify" and refused.refused_by_model

    client = MockLLMClient(
        [json.dumps({"sql": "SELECT Email FROM Customer"}), json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})]
    )
    repaired = plan_sql_question("How many customers?", CATALOG, client)
    assert repaired.status == "ok" and repaired.attempts == 2
    assert "sql.pii" in client.calls[1][-1]["content"]  # the repair prompt names the violation


def test_unused_join_is_rejected_unless_deduplicated() -> None:
    unused = (
        "SELECT t.Name FROM Track t JOIN InvoiceLine il ON il.TrackId = t.TrackId"
    )
    assert "sql.unused_join" in codes(unused)
    validate_sql(unused.replace("SELECT t.Name", "SELECT DISTINCT t.Name"), CATALOG)
    validate_sql(
        "SELECT t.Name, il.UnitPrice FROM Track t JOIN InvoiceLine il ON il.TrackId = t.TrackId",
        CATALOG,
    )


def test_bridge_and_set_joins_are_not_unused() -> None:
    # A bridge on the join path: InvoiceLine only links Track to Invoice.
    validate_sql(
        "SELECT t.Name, i.Total FROM Track t JOIN InvoiceLine il ON il.TrackId = t.TrackId "
        "JOIN Invoice i ON i.InvoiceId = il.InvoiceId",
        CATALOG,
    )
    # Rows used as a set: duplicates cannot change IN, EXISTS or INTERSECT.
    validate_sql(
        "SELECT Name FROM Track WHERE TrackId NOT IN (SELECT il.TrackId FROM InvoiceLine il "
        "JOIN Invoice i ON i.InvoiceId = il.InvoiceId)",
        CATALOG,
    )
    validate_sql(
        "SELECT t.Name FROM Track t INTERSECT SELECT t.Name FROM Track t "
        "JOIN InvoiceLine il ON il.TrackId = t.TrackId",
        CATALOG,
    )
    # The last table of a chain is still dangling, and the advice keeps it as a filter.
    with pytest.raises(SqlValidationFailed) as err:
        validate_sql(
            "SELECT t.Name FROM Track t JOIN InvoiceLine il ON il.TrackId = t.TrackId "
            "JOIN Invoice i ON i.InvoiceId = il.InvoiceId",
            CATALOG,
        )
    message = next(e.message for e in err.value.errors if e.code == "sql.unused_join")
    assert "Invoice is joined" in message and "EXISTS" in message


def test_untokenizable_sql_is_a_validation_error() -> None:
    assert "sql.parse" in codes("SELECT Name FROM Genre WHERE Name = 'unterminated")


def test_fan_out_aggregates_are_rejected() -> None:
    inflated = (
        "SELECT SUM(i.Total) FROM Invoice i JOIN InvoiceLine il ON il.InvoiceId = i.InvoiceId"
    )
    assert "sql.fan_out" in codes(inflated)
    validate_sql(inflated.replace("SUM(i.Total)", "COUNT(DISTINCT i.InvoiceId)"), CATALOG)
    validate_sql(inflated.replace("SUM(i.Total)", "MAX(i.Total)"), CATALOG)
    # Many-side measure grouped by a one-side label: exact.
    validate_sql(
        "SELECT c.Country, SUM(i.Total) FROM Invoice i JOIN Customer c "
        "ON i.CustomerId = c.CustomerId GROUP BY c.Country",
        CATALOG,
    )


def test_identifiers_keep_catalog_case() -> None:
    sql = validate_sql("select name from genre", CATALOG).compiled.sql
    assert '"Genre"' in sql and '"Name"' in sql


ROW_FILTER_PROBES = [
    "SELECT COUNT(*) FROM Customer",
    "SELECT COUNT(*) FROM Customer AS c WHERE 1 = 1",
    "SELECT COUNT(*) FROM (SELECT CustomerId FROM Customer) t",
    "WITH all_c AS (SELECT CustomerId FROM Customer) SELECT COUNT(*) FROM all_c",
    "SELECT COUNT(*) FROM (SELECT CustomerId FROM Customer UNION ALL SELECT CustomerId FROM Customer) t",
    "SELECT COUNT(*) FROM chinook.Customer",  # qualified with the catalog's own tenant id
    "WITH customer AS (SELECT CustomerId FROM Customer) SELECT COUNT(*) FROM customer",  # named like the table
]

USA_INVOICES = "SELECT COUNT(*) FROM Invoice i JOIN Customer c ON i.CustomerId = c.CustomerId WHERE c.Country = 'USA'"
INDIRECT_PROBES = [
    # Never mentions Customer: the filter must still reach Invoice through its join path.
    "SELECT COUNT(*) FROM Invoice",
    "SELECT COUNT(*) FROM (SELECT InvoiceId FROM Invoice) t",
    "SELECT COUNT(*) FROM Invoice i JOIN InvoiceLine il ON il.InvoiceId = i.InvoiceId "
    "WHERE il.InvoiceLineId IS NULL OR TRUE",
]


def test_a_table_qualified_with_the_catalogs_own_tenant_is_that_table() -> None:
    # The catalog summary the model reads starts with `tenant=<id>`, and on Databricks the model
    # often writes it as the schema. Only that qualifier is accepted, and it is dropped, so the
    # configured schema still applies; any other schema, or a catalog part, is refused.
    sql = validate_sql("SELECT COUNT(*) FROM \"chinook\".\"Customer\" AS c WHERE c.Country = 'USA'", CATALOG).compiled.sql
    assert "chinook" not in sql.lower()
    validate_sql("SELECT c.Country FROM CHINOOK.Customer c", CATALOG)
    beside = "WITH customer AS (SELECT Name FROM Genre) SELECT Country FROM chinook.Customer"
    assert 'FROM "Customer" AS "customer"' in validate_sql(beside, CATALOG).compiled.sql
    for other in ("SELECT COUNT(*) FROM other.Customer", "SELECT COUNT(*) FROM main.chinook.Customer"):
        with pytest.raises(SqlValidationFailed) as info:
            validate_sql(other, CATALOG)
        assert {e.code for e in info.value.errors} == {"sql.unknown_table"}


@pytest.mark.parametrize("sql", ROW_FILTER_PROBES)
def test_row_filters_cannot_be_escaped(sql: str) -> None:
    from secure_query.demo.load_chinook import DUCKDB_PATH
    from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    import duckdb

    usa = Eq(
        op="eq",
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    filtered = validate_sql(sql, CATALOG, row_filters=[usa]).compiled.sql
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        allowed = con.execute("SELECT COUNT(*) FROM Customer WHERE Country = 'USA'").fetchone()[0]
        got = con.execute(filtered).fetchone()[0]
    finally:
        con.close()
    assert got in (allowed, 2 * allowed)  # UNION ALL doubles the filtered rows, never more


@pytest.mark.parametrize("sql", INDIRECT_PROBES)
def test_row_filters_reach_related_tables(sql: str) -> None:
    from secure_query.demo.load_chinook import DUCKDB_PATH
    from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    import duckdb

    usa = Eq(
        op="eq",
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    filtered = validate_sql(sql, CATALOG, row_filters=[usa]).compiled.sql
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    try:
        got = con.execute(filtered).fetchone()[0]
        expected = con.execute(
            USA_INVOICES.replace(
                "FROM Invoice i", "FROM Invoice i JOIN InvoiceLine il ON il.InvoiceId = i.InvoiceId"
            )
            if "InvoiceLine" in sql
            else USA_INVOICES
        ).fetchone()[0]
    finally:
        con.close()
    assert got == expected


def test_row_filter_on_unrelated_table_is_rejected() -> None:
    from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue

    usa = Eq(
        op="eq",
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    cut = CATALOG.model_copy(
        update={"join_keys": [jk for jk in CATALOG.join_keys if jk.left_table != "PlaylistTrack"]}
    )
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql("SELECT Name FROM Playlist", cut, row_filters=[usa])
    assert "sql.row_filter_unreachable" in {e.code for e in info.value.errors}


def test_sql_path_refuses_when_two_readings_disagree() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    customers = json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})
    invoices = json.dumps({"sql": "SELECT COUNT(*) FROM Invoice"})

    def probe(query):
        return [(59,)] if "Customer" in query.sql else [(412,)]

    def plan(check_sql: str):
        return plan_sql_question(
            "How many customers are there?",
            CATALOG,
            MockLLMClient([customers]),
            value_probe=probe,
            check_client=MockLLMClient([check_sql]),
        )

    split = plan(invoices)
    assert split.clarify_code == "unstable_answer" and split.blocked is not None
    assert "Customer" in split.blocked.sql and "Invoice" in split.second_blocked.sql  # both readings kept
    agreed = plan(customers)
    assert agreed.status == "ok"


def test_self_consistency_gate_runs_each_distinct_query_once() -> None:
    """Readings that agree on the query share its run; different queries each run once."""
    import json

    from secure_query.planner import MockLLMClient, sql_plan

    calls: list[str] = []

    def probe(query):
        calls.append(query.sql)
        return [(59,)]

    customers = json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})
    result = sql_plan.plan_sql_question(
        "How many customers are there?",
        CATALOG,
        MockLLMClient([customers]),
        value_probe=probe,
        check_client=MockLLMClient([customers]),
    )
    assert result.status == "ok"
    assert len(calls) == 1  # the same query, run once for both readings
    assert len(result.gate_fingerprints) == 1

    calls.clear()
    other = json.dumps({"sql": "SELECT COUNT(CustomerId) FROM Customer"})
    result = sql_plan.plan_sql_question(
        "How many customers are there?", CATALOG, MockLLMClient([customers]), value_probe=probe,
        check_client=MockLLMClient([other]),
    )
    assert result.status == "ok" and len(calls) == 2 and len(set(calls)) == 2


def test_readings_share_value_lookups() -> None:
    """Grounding and the stored-value check of both readings send each lookup once."""
    import json

    from secure_query.planner import MockLLMClient, sql_plan

    calls: list[str] = []

    def probe(query):
        calls.append(query.sql)
        return [("Rock",)] if "LIKE" in query.sql else [(1297,)]

    rock = json.dumps({"sql": "SELECT COUNT(*) FROM Track JOIN Genre ON Track.GenreId = Genre.GenreId "
                              "WHERE Genre.Name = 'rock'"})
    result = sql_plan.plan_sql_question(
        "How many rock tracks?", CATALOG, MockLLMClient([rock]), value_probe=probe,
        check_client=MockLLMClient([rock]),
    )
    assert result.status == "ok" and "'Rock'" in result.compiled.sql
    assert len(calls) == len(set(calls)) == 2  # one lookup, one answer query


def test_once_per_query_waits_for_a_run_in_flight_and_shares_failures() -> None:
    import threading
    from types import SimpleNamespace

    from secure_query.planner.sql_plan import _OncePerQuery

    started, release, calls = threading.Event(), threading.Event(), []

    def slow(query):
        calls.append(query.sql)
        started.set()
        release.wait(5)
        return [(1,)]

    once, query = _OncePerQuery(slow), SimpleNamespace(sql="SELECT 1")
    results: list = []
    first = threading.Thread(target=lambda: results.append(once(query)))
    first.start()
    started.wait(5)
    second = threading.Thread(target=lambda: results.append(once(query)))
    second.start()
    release.set()
    first.join(5)
    second.join(5)
    assert calls == ["SELECT 1"] and results == [[(1,)], [(1,)]]

    def broken(query):
        calls.append(query.sql)
        raise RuntimeError("rejected")

    once, calls[:] = _OncePerQuery(broken), []
    for _ in range(2):
        try:
            once(query)
        except RuntimeError as exc:
            assert str(exc) == "rejected"
        else:
            raise AssertionError("the failure was not shared")
    assert calls == ["SELECT 1"]


def test_database_error_refuses_as_invalid_not_unstable() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    broken = json.dumps({"sql": "SELECT COUNT(*) FROM Track WHERE CAST(Composer AS DOUBLE) > 1"})

    def probe(query):
        raise RuntimeError("Conversion Error: Could not convert string 'AC/DC' to DOUBLE")

    result = plan_sql_question(
        "How many tracks?", CATALOG, MockLLMClient([broken]), value_probe=probe,
        check_client=MockLLMClient([broken]),
    )
    assert result.status == "clarify" and result.clarify_code == "validation_failed"


def test_identical_query_agrees_even_when_capped_rows_differ() -> None:
    import itertools
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    same = json.dumps({"sql": "SELECT TrackId FROM Track"})
    runs = itertools.count()

    def capped_unordered(query):  # a different sample of a large result on each run
        start = next(runs)
        return [(n,) for n in range(start, start + 10)]

    result = plan_sql_question(
        "List the track ids", CATALOG, MockLLMClient([same]), value_probe=capped_unordered,
        check_client=MockLLMClient([same]),
    )
    assert result.status == "ok"


@pytest.mark.parametrize(
    ("one", "other", "status"),
    [
        ("SELECT t.TrackId AS id FROM Track AS t", "SELECT track.TrackId AS track_id FROM Track AS track", "ok"),
        ("SELECT TrackId AS id FROM Track ORDER BY id", "SELECT TrackId AS tid FROM Track ORDER BY tid", "ok"),
        ("SELECT TrackId AS id FROM Track ORDER BY id", "SELECT TrackId AS id FROM Track ORDER BY id DESC", "clarify"),
        ("SELECT TrackId AS id FROM Track", "SELECT TrackId AS id FROM Track WHERE TrackId > 5", "clarify"),
        ("SELECT a.Name AS track, b.Name AS genre FROM Track AS a JOIN Genre AS b ON a.GenreId = b.GenreId",
         "SELECT b.Name AS t, a.Name AS g FROM Track AS b JOIN Genre AS a ON b.GenreId = a.GenreId", "ok"),
    ],
)
def test_same_query_up_to_its_names_agrees_even_when_capped_rows_differ(one: str, other: str, status: str) -> None:
    """Only names may differ: another order or filter is another query, compared by its rows."""
    import itertools
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    runs = itertools.count()

    def capped_unordered(query):  # a different sample of a large result on each run
        start = next(runs)
        return [(n,) for n in range(start, start + 10)]

    result = plan_sql_question(
        "List the track ids", CATALOG, MockLLMClient([json.dumps({"sql": one})]), value_probe=capped_unordered,
        check_client=MockLLMClient([json.dumps({"sql": other})]),
    )
    assert result.status == status


def test_gate_compares_each_readings_own_columns() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    ranked = json.dumps({"sql": "SELECT Name FROM Genre GROUP BY Name ORDER BY COUNT(*) DESC LIMIT 1"})
    plain = json.dumps({"sql": "SELECT Name FROM Genre WHERE GenreId = 1"})

    def probe(query):  # the kernel appends the count to the ranked reading only
        return [("Rock", 1297)] if "COUNT" in query.sql.upper() else [("Rock",)]

    agreed = plan_sql_question(
        "Which genre has the most tracks?", CATALOG, MockLLMClient([ranked]), value_probe=probe,
        check_client=MockLLMClient([plain]),
    )
    assert agreed.status == "ok" and "COUNT" in agreed.compiled.sql.upper()  # the measure is still shown

    def text_or_number(query):  # the same number, once stored as text
        return [("9",)] if "= 1" in query.sql else [(9,)]

    two = json.dumps({"sql": "SELECT GenreId FROM Genre WHERE GenreId = 2"})
    assert plan_sql_question(
        "Which genre id?", CATALOG, MockLLMClient([plain.replace("Name", "GenreId")]), value_probe=text_or_number,
        check_client=MockLLMClient([two]),
    ).status == "ok"

    def differ(query):
        return [("Rock",)] if "= 1" in query.sql else [("Jazz",)]

    disagree = plan_sql_question(
        "Which genre?", CATALOG, MockLLMClient([plain]), value_probe=differ,
        check_client=MockLLMClient([plain.replace("= 1", "= 2")]),
    )
    assert disagree.clarify_code == "unstable_answer"


def test_gate_compares_readings_that_differ_only_in_showing_the_measure() -> None:
    """One reading shows the ranking measure, the other leaves it to the kernel: same answer."""
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    hidden = json.dumps({"sql": "SELECT Name FROM Genre GROUP BY Name ORDER BY COUNT(*) DESC LIMIT 2"})
    shown = json.dumps({"sql": "SELECT Name, COUNT(*) AS tracks FROM Genre GROUP BY Name ORDER BY tracks DESC LIMIT 2"})
    other = shown.replace("FROM Genre", "FROM Genre WHERE GenreId > 1")

    def probe(query):  # each query has two columns: the model's, or the kernel appended the count
        return [("Latin", 579), ("Metal", 374)] if "GENREID" in query.sql.upper() else [("Rock", 1297), ("Latin", 579)]

    def ask(first: str, second: str):
        return plan_sql_question(
            "Which two genres have the most tracks?", CATALOG, MockLLMClient([first]), value_probe=probe,
            check_client=MockLLMClient([second]),
        )

    assert ask(hidden, shown).status == "ok"
    assert ask(shown, hidden).status == "ok"
    assert ask(hidden, other).clarify_code == "unstable_answer"


def test_gate_serves_the_reading_that_shows_more_columns() -> None:
    """The same rows, one reading with more columns anywhere: they agree, and the wider is served."""
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    narrow = json.dumps({"sql": "SELECT Name FROM Genre WHERE GenreId < 3"})
    wide = json.dumps({"sql": "SELECT GenreId, Name FROM Genre WHERE GenreId < 3"})
    more_rows = json.dumps({"sql": "SELECT GenreId, Name FROM Genre WHERE GenreId < 4"})

    def probe(query):
        if "< 4" in query.sql:
            return [(1, "Rock"), (2, "Jazz"), (3, "Metal")]
        return [(1, "Rock"), (2, "Jazz")] if query.sql.count("GenreId") == 2 else [("Rock",), ("Jazz",)]

    def ask(first: str, second: str, values=probe):
        return plan_sql_question(
            "Which genres have an id below 3?", CATALOG, MockLLMClient([first]), value_probe=values,
            check_client=MockLLMClient([second]),
        )

    served = ask(narrow, wide)
    assert served.status == "ok" and served.from_second_reading
    assert served.compiled.sql.count("GenreId") == 2 and "GenreId" in served.source_sql  # the wider one
    kept = ask(wide, narrow)
    assert kept.status == "ok" and not kept.from_second_reading and kept.compiled.sql.count("GenreId") == 2
    trailing = json.dumps({"sql": "SELECT Name, GenreId FROM Genre WHERE GenreId < 3"})
    last = ask(narrow, trailing, lambda q: [("Rock", 1), ("Jazz", 2)] if q.sql.count("GenreId") == 2 else [("Rock",), ("Jazz",)])
    assert last.status == "ok" and last.from_second_reading  # wherever the extra column stands
    assert ask(narrow, more_rows).clarify_code == "unstable_answer"  # another row is another answer

    def one_value(query):  # a count of 2, and the id 2 beside a name
        return [(2,)] if "COUNT" in query.sql.upper() else [("Jazz", 2)]

    count = json.dumps({"sql": "SELECT COUNT(*) FROM Genre WHERE GenreId < 3"})
    named = json.dumps({"sql": "SELECT Name, GenreId FROM Genre WHERE GenreId = 2"})
    assert ask(count, named, one_value).clarify_code == "unstable_answer"


def test_a_table_joins_itself_on_one_column() -> None:
    """Products bought together, customers of one city, employees with one manager."""
    pairs = "FROM InvoiceLine a JOIN InvoiceLine b ON a.InvoiceId = b.InvoiceId AND a.TrackId < b.TrackId"
    validate_sql(f"SELECT a.TrackId, b.TrackId AS other, COUNT(DISTINCT a.InvoiceId) AS n {pairs} GROUP BY 1, 2", CATALOG)
    validate_sql(
        "SELECT a.LastName, b.LastName AS other FROM Customer a "
        "JOIN Customer b ON a.City = b.City AND a.CustomerId < b.CustomerId",
        CATALOG,
    )
    validate_sql(
        "SELECT DISTINCT a.InvoiceId FROM InvoiceLine a JOIN InvoiceLine b ON a.InvoiceId = b.InvoiceId "
        "WHERE a.TrackId = 1 AND b.TrackId = 2",
        CATALOG,
    )
    # Every line meets every other line of its invoice: nothing may be added up or counted over the pairs.
    assert codes(f"SELECT SUM(a.UnitPrice) AS s {pairs}") == {"sql.fan_out"}
    assert codes(f"SELECT COUNT(*) AS n {pairs}") == {"sql.fan_out"}
    assert "sql.join_not_allowed" in codes(
        "SELECT a.LastName FROM Customer a JOIN Customer b ON a.City = b.Country"
    )


def test_the_gate_takes_a_float_total_added_in_another_order_as_the_same() -> None:
    """A warehouse returned 2718202629.8114 and 2718202629.8076 for one total, a run apart."""
    import json
    from decimal import Decimal

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    one = json.dumps({"sql": "SELECT BillingCountry, SUM(Total) AS t FROM Invoice GROUP BY BillingCountry"})
    two = json.dumps({"sql": "SELECT BillingCountry, SUM(Total * 1) AS t FROM Invoice GROUP BY BillingCountry"})

    def agree(first, second) -> bool:
        result = plan_sql_question(
            "Sales by country?", CATALOG, MockLLMClient([one]), check_client=MockLLMClient([two]),
            value_probe=lambda query: [("USA", second if "* 1" in query.sql else first), ("Chile", 1.5)],
        )
        return result.status == "ok"

    assert agree(2718202629.8114, 2718202629.8076)
    assert agree(51.06125, 51.06124999999999)  # on the edge of the fourth decimal
    assert agree(Decimal("5.10"), Decimal("5.1000")) and agree(Decimal("5.10"), 5.1) and agree(Decimal("7.00"), 7)
    assert not agree(2718202629.81, 2718202712.44)  # one more order
    assert not agree(20070101311332, 20070101311333)  # an order number, whole or stored as a float
    assert not agree(20070101311332.0, 20070101311333.0)
    assert not agree(0.0512, 0.0513)


def test_gate_serves_two_years_side_by_side_or_one_under_the_other() -> None:
    """The same totals, a row for each year or a column: they agree, and the columns are served."""
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    long = json.dumps({"sql": "SELECT BillingCountry, YEAR(InvoiceDate) AS y, SUM(Total) AS t FROM Invoice GROUP BY 1, 2"})
    wide = json.dumps(
        {"sql": "SELECT BillingCountry, SUM(Total) FILTER (WHERE YEAR(InvoiceDate) = 2009) AS a, "
                "SUM(Total) FILTER (WHERE YEAR(InvoiceDate) = 2010) AS b FROM Invoice GROUP BY 1"}
    )  # fmt: skip
    years = [("USA", 2009, 10.5), ("USA", 2010, 12.0), ("Chile", 2009, 3.0), ("Chile", 2010, 2.0)]

    def ask(first: str, second: str, across, down=years):
        return plan_sql_question(
            "How did sales change from 2009 to 2010 by country?", CATALOG, MockLLMClient([first]),
            value_probe=lambda query: across if "FILTER" in query.sql else down,
            check_client=MockLLMClient([second]),
        )

    same = [("Chile", 3.0, 2.0), ("USA", 10.5, 12.0)]
    served = ask(long, wide, same)
    assert served.status == "ok" and served.from_second_reading and "FILTER" in served.compiled.sql
    kept = ask(wide, long, same)
    assert kept.status == "ok" and not kept.from_second_reading and "FILTER" in kept.compiled.sql
    assert ask(long, wide, [("Chile", 3.0, 2.0, -1.0), ("USA", 10.5, 12.0, 1.5)]).status == "ok"  # and the change
    one_row = ask(long, wide, [(10.5, 12.0)], [(2009, 10.5), (2010, 12.0)])  # no country
    assert one_row.status == "ok" and one_row.from_second_reading
    for other in (
        [("Chile", 3.0, 2.0), ("USA", 10.5, 12.5)],  # one number differs
        [("Chile", 3.0, 12.0), ("USA", 10.5, 2.0)],  # the right numbers, one beside another country
        [("Chile", 3.0, 3.0), ("USA", 10.5, 10.5)],  # one year twice
        [("Chile", 3.0), ("USA", 10.5)],  # a year is missing
        [("Chile", 3.0, 2.0)],  # a country is missing
        [],
    ):
        assert ask(long, wide, other).clarify_code == "unstable_answer"
        assert ask(wide, long, other).clarify_code == "unstable_answer"
    twice = [("USA", 2009, 10.5), ("USA", 2010, 10.5), ("Chile", 2009, 3.0), ("Chile", 2010, 3.0)]
    assert ask(long, wide, same, twice).clarify_code == "unstable_answer"  # 2009's numbers in both rows


def test_gate_serves_the_reading_with_the_repeated_rows() -> None:
    """The same rows, one reading with DISTINCT: they agree, and the rows as returned are served (P24)."""
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    once = json.dumps({"sql": "SELECT DISTINCT BillingCountry FROM Invoice WHERE Total > 20"})
    many = json.dumps({"sql": "SELECT BillingCountry FROM Invoice WHERE Total > 20"})
    other_repeats = json.dumps({"sql": "SELECT BillingCountry FROM Invoice WHERE Total > 19"})
    fewer = json.dumps({"sql": "SELECT BillingCountry FROM Invoice WHERE Total > 25"})

    def probe(query):
        if "> 19" in query.sql:  # the same rows, repeated differently
            return [("USA",), ("Chile",), ("Chile",)]
        if "> 25" in query.sql:  # repeats, but not the same rows
            return [("USA",), ("USA",)]
        return [("USA",), ("Chile",)] if "DISTINCT" in query.sql.upper() else [("USA",), ("Chile",), ("USA",)]

    def ask(first: str, second: str):
        return plan_sql_question(
            "Which countries billed an invoice over 20?", CATALOG, MockLLMClient([first]), value_probe=probe,
            check_client=MockLLMClient([second]),
        )

    served = ask(once, many)
    assert served.status == "ok" and served.from_second_reading and "DISTINCT" not in served.compiled.sql.upper()
    kept = ask(many, once)
    assert kept.status == "ok" and not kept.from_second_reading and "DISTINCT" not in kept.compiled.sql.upper()
    assert ask(many, other_repeats).clarify_code == "unstable_answer"  # both repeat rows, differently
    assert ask(once, fewer).clarify_code == "unstable_answer"  # other rows

def test_sql_path_applies_row_filters() -> None:
    import json

    from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue
    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    usa = Eq(
        op="eq",
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    filtered = plan_sql_question(
        "How many invoices are there?",
        CATALOG,
        MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) FROM Invoice"})]),
        row_filters=[usa],
    )
    assert filtered.status == "ok" and "EXISTS" in filtered.compiled.sql


def test_fan_out_through_a_cte_is_still_checked() -> None:
    """A pass-through CTE has its base table's grain: the bypass is closed."""
    bypass = (
        "WITH i AS (SELECT InvoiceId, CustomerId, Total FROM Invoice) "
        "SELECT c.Country, SUM(c.SupportRepId) FROM Customer c JOIN i ON i.CustomerId = c.CustomerId "
        "GROUP BY c.Country"
    )
    assert "sql.fan_out" in codes(bypass)
    derived = (
        "SELECT c.Country, SUM(c.SupportRepId) FROM Customer c "
        "JOIN (SELECT CustomerId FROM Invoice) i ON i.CustomerId = c.CustomerId GROUP BY c.Country"
    )
    assert "sql.fan_out" in codes(derived)
    # Many-side measure through a pass-through CTE: exact, allowed.
    validate_sql(
        "WITH i AS (SELECT InvoiceId, CustomerId, Total FROM Invoice) SELECT c.Country, SUM(i.Total) "
        "FROM i JOIN Customer c ON i.CustomerId = c.CustomerId GROUP BY c.Country",
        CATALOG,
    )


def test_pre_aggregated_subquery_joined_on_its_key_is_allowed() -> None:
    validate_sql(
        "SELECT c.Country, SUM(t.spend) FROM Customer c JOIN "
        "(SELECT CustomerId, SUM(Total) AS spend FROM Invoice GROUP BY CustomerId) t "
        "ON t.CustomerId = c.CustomerId GROUP BY c.Country",
        CATALOG,
    )


def test_a_derived_side_with_several_rows_per_key_is_refused() -> None:
    assert "sql.fan_out" in codes(
        "SELECT c.Country, SUM(c.SupportRepId) FROM Customer c JOIN "
        "(SELECT DISTINCT CustomerId, BillingCity FROM Invoice) i ON i.CustomerId = c.CustomerId GROUP BY c.Country"
    )
    # Distinct customers meet each customer once.
    validate_sql(
        "SELECT c.Country, SUM(c.SupportRepId) FROM Customer c JOIN "
        "(SELECT DISTINCT CustomerId FROM Invoice) i ON i.CustomerId = c.CustomerId GROUP BY c.Country",
        CATALOG,
    )


def test_pass_through_cte_limit_is_pushed_in() -> None:
    """WITH i AS (SELECT …) SELECT * FROM i LIMIT 10 must not scan the whole table."""
    import sqlglot

    compiled = validate_sql(
        "WITH i AS (SELECT InvoiceId, Total FROM Invoice) SELECT * FROM i LIMIT 10",
        CATALOG,
    ).compiled.sql
    tree = sqlglot.parse_one(compiled, read="duckdb")
    cte = (tree.ctes or [])[0].this
    assert cte.args.get("limit") is not None
    assert int(cte.args["limit"].expression.this) == 10


@pytest.mark.parametrize(
    "outer",
    [
        "SELECT * FROM i ORDER BY Total DESC LIMIT 3",  # top-n needs every row
        "SELECT * FROM i LIMIT 3 OFFSET 5",
        "SELECT * FROM i WHERE Total > 10 LIMIT 3",
        "SELECT DISTINCT Total FROM i LIMIT 3",
        "SELECT InvoiceId, ROW_NUMBER() OVER (ORDER BY Total) AS r FROM i LIMIT 3",
        "SELECT i.Total, c.Country FROM i JOIN Customer c ON i.CustomerId = c.CustomerId LIMIT 3",
    ],
)
def test_cte_limit_is_not_pushed_when_the_outer_query_needs_more_rows(outer: str) -> None:
    import sqlglot

    out = validate_sql(
        f"WITH i AS (SELECT InvoiceId, CustomerId, Total FROM Invoice) {outer}", CATALOG
    ).compiled.sql
    cte = sqlglot.parse_one(out, read="duckdb").ctes[0].this
    assert cte.args.get("limit") is None


def test_pushed_limit_returns_the_same_rows_as_the_original() -> None:
    import duckdb

    from secure_query.demo.load_chinook import DUCKDB_PATH

    if not Path(DUCKDB_PATH).exists():
        pytest.skip("Chinook DuckDB not loaded")
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    sql = "WITH i AS (SELECT InvoiceId, Total FROM Invoice) SELECT * FROM i ORDER BY Total DESC, InvoiceId LIMIT 3"
    assert con.execute(validate_sql(sql, CATALOG).compiled.sql).fetchall() == con.execute(sql).fetchall()


def test_ordered_limit_breaks_ties_on_every_output_column() -> None:
    out = validate_sql(
        "SELECT BillingCountry, COUNT(*) AS n FROM Invoice GROUP BY BillingCountry ORDER BY n DESC LIMIT 5",
        CATALOG,
    ).compiled.sql
    assert out.endswith("ORDER BY \"n\" DESC, 1, 2 LIMIT 5")


def test_subquery_limit_is_pushed_in() -> None:
    import sqlglot

    out = validate_sql("SELECT * FROM (SELECT InvoiceId FROM Invoice) AS s LIMIT 7", CATALOG).compiled.sql
    inner = sqlglot.parse_one(out, read="duckdb").find(exp.Subquery).this
    assert int(inner.args["limit"].expression.this) == 7


def test_select_star_cte_bypass_is_grain_checked_without_pii() -> None:
    """The review's probe, on a catalog where SELECT * is not already stopped by PII."""
    no_pii = CATALOG.model_copy(
        update={
            "tables": [
                t.model_copy(update={"columns": [c.model_copy(update={"pii_risk": "none"}) for c in t.columns]})
                for t in CATALOG.tables
            ]
        }
    )
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(
            "WITH i AS (SELECT * FROM Invoice) SELECT c.Country, SUM(c.SupportRepId) "
            "FROM Customer c JOIN i ON i.CustomerId = c.CustomerId GROUP BY c.Country",
            no_pii,
        )
    assert {e.code for e in info.value.errors} == {"sql.fan_out"}


def test_sql_is_prompted_and_parsed_in_the_catalog_dialect() -> None:
    """M8: a Postgres catalog is prompted for PostgreSQL and parsed as postgres."""
    from secure_query.planner.sql_plan import sql_system_prompt

    pg = CATALOG.model_copy(update={"sql_dialect": "postgres"})
    assert "PostgreSQL" in sql_system_prompt("postgres") and "DuckDB" not in sql_system_prompt("postgres")
    validate_sql("SELECT Name FROM Genre WHERE Name ILIKE 'r%'", pg)  # postgres syntax parses
    with pytest.raises(SqlValidationFailed):
        validate_sql("SELECT strptime(Name, '%Y') FROM Genre", pg)  # duckdb-only function


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.Country, COUNT(*) FROM Customer c JOIN Invoice i ON c.CustomerId = i.CustomerId OR TRUE GROUP BY 1",
        "SELECT g.Name, t.Name FROM Genre g JOIN Track t ON g.GenreId = t.GenreId OR t.Milliseconds > 0",
        "SELECT g.Name FROM Genre g JOIN Track t ON NOT (g.GenreId = t.GenreId)",
    ],
)
def test_join_on_must_be_anded_equalities(sql: str) -> None:
    """Review probe: an approved key inside OR / NOT is a cross join, and inflates aggregates."""
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, CATALOG)
    assert "sql.join" in {e.code for e in info.value.errors}


def test_join_on_may_add_conditions_with_and() -> None:
    validate_sql(
        "SELECT g.Name, t.Name FROM Genre g JOIN Track t ON g.GenreId = t.GenreId AND t.Milliseconds > 0",
        CATALOG,
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT repeat(Name, 2000000000) FROM Genre",
        "SELECT lpad(Name, 2000000000, 'x') FROM Genre",
        "SELECT generate_series(1, 2000000000) FROM Genre",
        "SELECT range(2000000000) FROM Genre",
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT n FROM r",
    ],
)
def test_unbounded_memory_queries_are_refused(sql: str) -> None:
    """Review probe: a statement timeout bounds time, not memory, in an in-process DuckDB."""
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, CATALOG)
    assert {e.code for e in info.value.errors} & {"sql.function", "sql.recursive"}


def test_databricks_double_quoted_identifier_is_refused() -> None:
    """Review probe: in Databricks "Name" is the string 'Name', so this filter is never true."""
    from secure_query.planner.sql_plan import sql_system_prompt

    dbx = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql('SELECT "Name" FROM "Genre" WHERE "Name" = \'Rock\'', dbx)
    assert "sql.quoted_identifier" in {e.code for e in info.value.errors}
    assert "Rock" in validate_sql("SELECT `Name` FROM `Genre` WHERE `Name` = 'Rock'", dbx).compiled.sql
    assert "backticks" in sql_system_prompt("databricks")
    assert "Double-quote identifiers" in sql_system_prompt("postgres")
    validate_sql('SELECT "Name" FROM "Genre" WHERE "Name" = \'Rock\'', CATALOG)  # duckdb: identifiers


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COLUMNS('Email') FROM Customer",
        "SELECT COLUMNS(*) FROM Customer",
        "SELECT COLUMNS(x -> x LIKE 'Em%') FROM Customer",
        "SELECT #12 FROM Customer",
        "SELECT MAX(COLUMNS('Email')) FROM Customer",
        "SELECT FirstName FROM Customer WHERE COLUMNS('Email') LIKE 'a%'",
        "WITH x AS (SELECT #12 AS e FROM Customer) SELECT e FROM x",
        "SELECT STRUCT(*) FROM Customer",
    ],
)
def test_allowlist_rejects_column_bypasses(sql: str) -> None:
    """COLUMNS(), #n, STRUCT(*) read PII without becoming Column refs — must refuse."""
    assert codes(sql) & {"sql.function", "sql.forbidden", "sql.pii", "sql.star"}


@pytest.mark.parametrize(
    "sql",
    [
        "WITH j AS ("
        "SELECT i.Total AS t, il.Quantity AS q FROM Invoice i "
        "JOIN InvoiceLine il ON i.InvoiceId = il.InvoiceId"
        ") SELECT SUM(t) FROM j",
        "SELECT SUM(t) FROM ("
        "SELECT i.Total AS t FROM Invoice i "
        "JOIN InvoiceLine il ON i.InvoiceId = il.InvoiceId"
        ") s",
    ],
)
def test_fan_out_laundered_through_cte_is_refused(sql: str) -> None:
    assert "sql.fan_out" in codes(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.FirstName, s.n FROM Customer c JOIN "
        "(SELECT TrackId AS k, Name AS n FROM Track) s ON c.CustomerId = s.k",
        "SELECT COUNT(DISTINCT a.TrackId) FROM Track a JOIN "
        "(SELECT TrackId AS k FROM Track) b ON b.k = b.k",
    ],
)
def test_derived_join_side_does_not_bypass_allowlist(sql: str) -> None:
    assert codes(sql) & {"sql.join", "sql.join_not_allowed", "sql.join_unknown_grain"}


def test_limit_percent_is_refused() -> None:
    assert "sql.limit" in codes("SELECT Name FROM Track LIMIT 100 PERCENT")


def test_session_helpers_are_refused() -> None:
    assert "sql.function" in codes("SELECT VERSION()")
    assert "sql.function" in codes("SELECT CURRENT_USER")


def test_a_subquery_named_like_a_table_is_not_taken_for_it() -> None:
    """It was: a total over it trusted the table's key, and Postgres read the table instead."""
    several = "(SELECT c.CustomerId, i.InvoiceId FROM Customer c JOIN Invoice i ON i.CustomerId = c.CustomerId)"
    total = "SELECT SUM(i.Total) AS t FROM Invoice i JOIN customer c ON i.CustomerId = c.CustomerId"
    assert codes(f"WITH customer AS {several} {total}") == {"sql.fan_out"}
    validate_sql(f"WITH customer AS (SELECT CustomerId FROM Customer) {total}", CATALOG)
    free = "WITH customer AS (SELECT Country FROM Customer), customer_2 AS (SELECT Name FROM Genre) SELECT Name FROM customer_2"
    assert '"customer_3" AS' in validate_sql(free, CATALOG).compiled.sql
    one = "WITH customer AS (SELECT Country FROM Customer WHERE Country = 'USA') SELECT Country FROM customer"
    sql = validate_sql(one, CATALOG.model_copy(update={"sql_dialect": "postgres"})).compiled.sql
    assert sql.count('"Customer"') == 1 and 'FROM "customer_2"' in sql


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "databricks"])
def test_sorting_by_an_output_named_like_a_table_is_not_a_whole_row(dialect: str) -> None:
    """`WITH total AS (... AS total) ... ORDER BY total` sorts by the column; a row stays refused."""
    catalog = CATALOG.model_copy(update={"sql_dialect": dialect})
    counted = "(SELECT Country, COUNT(*) AS total FROM Customer GROUP BY Country)"
    for sql in (
        f"WITH total AS {counted} SELECT Country, total FROM total ORDER BY total DESC",
        f"WITH total AS {counted} SELECT Country, total - 5 AS gap FROM total AS gap ORDER BY gap",
        f"WITH gap AS {counted} SELECT a.Country, a.total - 5 AS gap FROM gap a ORDER BY ABS(gap)",
        "SELECT CustomerId AS c FROM Customer c ORDER BY c",
    ):
        validate_sql(sql, catalog)
    for sql in (
        "SELECT CustomerId FROM Customer c ORDER BY c",
        "SELECT CustomerId AS c FROM Customer c ORDER BY LENGTH(CAST(c AS VARCHAR))",
        "SELECT CustomerId, RANK() OVER (ORDER BY c) AS c FROM Customer c",
        "SELECT CustomerId AS c FROM Customer c WHERE EXISTS (SELECT 1 FROM Invoice i WHERE CAST(c AS VARCHAR) = 'x')",
    ):
        with pytest.raises(SqlValidationFailed) as info:
            validate_sql(sql, catalog)
        assert {e.code for e in info.value.errors} <= {"sql.whole_row", "sql.unknown_column"}


def test_postgres_whole_row_and_star_casts_are_refused() -> None:
    pg = CATALOG.model_copy(update={"sql_dialect": "postgres"})
    for sql in (
        "SELECT c FROM Customer c",
        "SELECT CAST(c.* AS TEXT) FROM Customer c",
        "SELECT COUNT(c.*) FROM Customer c",
    ):
        with pytest.raises(SqlValidationFailed) as info:
            validate_sql(sql, pg)
        assert {e.code for e in info.value.errors} & {"sql.whole_row", "sql.star", "sql.forbidden"}


def test_databricks_version_sample_struct_are_refused() -> None:
    dbx = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    for sql in (
        "SELECT FirstName FROM Customer VERSION AS OF 1",
        "SELECT FirstName FROM Customer TABLESAMPLE (10 PERCENT)",
        "SELECT struct(*) FROM Customer",
        "SELECT current_user()",
    ):
        with pytest.raises(SqlValidationFailed) as info:
            validate_sql(sql, dbx)
        assert {e.code for e in info.value.errors} & {"sql.forbidden", "sql.function"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM Artist WHERE NOT EXISTS (SELECT 1 FROM Album WHERE Album.ArtistId = Artist.ArtistId)",
        "SELECT a.Name FROM Artist a WHERE NOT EXISTS (SELECT 1 FROM Album b WHERE b.ArtistId = a.ArtistId)",
        "SELECT COUNT(*) FROM Track t WHERE t.Milliseconds = "
        "(SELECT MAX(t2.Milliseconds) FROM Track t2 WHERE t2.AlbumId = t.AlbumId)",
    ],
)
def test_correlated_subquery_may_reference_the_outer_table(sql: str) -> None:
    validate_sql(sql, CATALOG)


@pytest.mark.parametrize(
    "sql,code",
    [
        (
            "SELECT c.FirstName FROM Customer c WHERE EXISTS "
            "(SELECT 1 FROM Invoice i WHERE i.CustomerId = c.CustomerId AND c.Email LIKE 'a%')",
            "sql.pii",
        ),
        (
            "SELECT a.Name FROM Artist a WHERE EXISTS (SELECT 1 FROM Album b WHERE b.ArtistId = a.ArtistId "
            "AND EXISTS (SELECT 1 FROM Customer k WHERE k.Email = a.Name))",
            "sql.pii",
        ),
        (
            "SELECT c.FirstName FROM Customer c WHERE EXISTS (SELECT 1 FROM Invoice i WHERE i.CustomerId = c.Nope)",
            "sql.unknown_column",
        ),
        (
            "SELECT c.FirstName FROM Customer c WHERE EXISTS (SELECT 1 FROM Invoice i WHERE i.CustomerId = zz.CustomerId)",
            "sql.unknown_column",
        ),
    ],
)
def test_correlated_reference_gets_the_same_catalog_and_pii_checks(sql: str, code: str) -> None:
    assert code in codes(sql)


def test_correlated_subquery_keeps_the_outer_row_filter() -> None:
    from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue

    usa = Eq(column=ColumnRef(table_id="Customer", column_id="Country"), value=LiteralValue(type="string", value="USA"))
    sql = validate_sql(
        "SELECT COUNT(*) FROM Customer c WHERE EXISTS (SELECT 1 FROM Invoice i WHERE i.CustomerId = c.CustomerId)",
        CATALOG,
        row_filters=(usa,),
    ).compiled.sql
    assert sql.count("'USA'") >= 1 and '"_rf_row"."Country" = \'USA\'' in sql


def test_gate_plans_both_readings_at_the_same_time() -> None:
    """Two readings that each take 0.2 s finish in well under 0.4 s."""
    import json
    import time

    from secure_query.planner.sql_plan import plan_sql_question

    class Slow:
        def complete(self, messages):
            time.sleep(0.2)
            return json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})

    started = time.perf_counter()
    result = plan_sql_question(
        "How many customers are there?", CATALOG, Slow(), value_probe=lambda query: [(59,)], check_client=Slow()
    )
    assert result.status == "ok" and len(result.gate_fingerprints) == 1
    assert time.perf_counter() - started < 0.35


def test_gate_discards_the_second_reading_when_the_first_refuses() -> None:
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    refusal = json.dumps({"cannot_answer": True, "reason": "no such table"})
    answer = json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})
    result = plan_sql_question(
        "How many spaceships?", CATALOG, MockLLMClient([refusal]), value_probe=lambda query: [(59,)],
        check_client=MockLLMClient([answer]),
    )
    assert result.status == "clarify" and result.clarify_code == "planner_refusal"


def test_gate_compares_the_whole_answer_not_the_first_rows() -> None:
    """Two readings that agree on their first 50 rows and differ later are different answers."""
    import json

    from secure_query.planner import MockLLMClient
    from secure_query.planner.sql_plan import plan_sql_question

    first = json.dumps({"sql": "SELECT TrackId FROM Track"})
    second = json.dumps({"sql": "SELECT TrackId FROM Track WHERE TrackId <= 60"})

    def rows(limit: int):
        def probe(query):
            total = 60 if "<= 60" in query.sql else 80
            return [(n,) for n in range(1, min(total, limit) + 1)]

        return probe

    lookups_only = plan_sql_question(
        "List the track ids", CATALOG, MockLLMClient([first]), value_probe=rows(50), check_client=MockLLMClient([second])
    )
    assert lookups_only.status == "ok"  # the gap this test documents: 50 equal rows look like agreement
    whole = plan_sql_question(
        "List the track ids", CATALOG, MockLLMClient([first]), value_probe=rows(50), answer_probe=rows(1000),
        check_client=MockLLMClient([second]),
    )
    assert whole.status == "clarify" and whole.clarify_code == "unstable_answer"


def test_current_date_is_allowed_but_not_who_or_where() -> None:
    validate_sql("SELECT InvoiceId FROM Invoice WHERE YEAR(CURRENT_DATE) - YEAR(InvoiceDate) > 10", CATALOG)
    validate_sql("SELECT COUNT(*) FROM Invoice WHERE InvoiceDate < CURRENT_TIMESTAMP", CATALOG)
    assert "sql.function" in codes("SELECT CURRENT_USER FROM Genre")
    assert codes("SELECT CURRENT_SCHEMA FROM Genre")  # rejected (parsed here as an unknown column)


def test_two_tables_pointing_at_the_same_key_may_join_but_not_be_summed() -> None:
    # InvoiceLine.TrackId and PlaylistTrack.TrackId both point at Track.TrackId.
    validate_sql(
        "SELECT DISTINCT pt.PlaylistId FROM InvoiceLine il JOIN PlaylistTrack pt ON pt.TrackId = il.TrackId",
        CATALOG,
    )
    # Many-to-many both ways: a total over either side is inflated.
    for summed in ("il.UnitPrice", "pt.PlaylistId"):
        assert "sql.fan_out" in codes(
            f"SELECT SUM({summed}) FROM InvoiceLine il JOIN PlaylistTrack pt ON pt.TrackId = il.TrackId"
        )
    # Columns that do not point at the same key stay unapproved.
    assert "sql.join_not_allowed" in codes(
        "SELECT DISTINCT pt.PlaylistId FROM InvoiceLine il JOIN PlaylistTrack pt ON pt.PlaylistId = il.TrackId"
    )


def test_fan_out_false_alarms_pass_and_real_fan_out_still_fails() -> None:
    # A grouped subquery is unique on its group key even when it joins tables.
    validate_sql(
        "SELECT SUM(t.total) FROM (SELECT il.InvoiceId AS invoice_id, SUM(il.UnitPrice) AS total "
        "FROM InvoiceLine il JOIN Track tr ON tr.TrackId = il.TrackId GROUP BY il.InvoiceId) t "
        "JOIN Invoice i ON i.InvoiceId = t.invoice_id",
        CATALOG,
    )
    # A column only in the CASE condition selects rows; the summed column decides.
    validate_sql(
        "SELECT SUM(CASE WHEN c.Country = 'USA' THEN i.Total ELSE 0 END) "
        "FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId",
        CATALOG,
    )
    # Pairing two single-row results repeats nothing.
    validate_sql(
        "SELECT a.n - b.n FROM (SELECT COUNT(*) AS n FROM Track) a "
        "CROSS JOIN (SELECT COUNT(*) AS n FROM Album al JOIN Artist ar ON ar.ArtistId = al.ArtistId) b",
        CATALOG,
    )
    # Still refused: summing the one side over the many side, through a condition or not.
    assert "sql.fan_out" in codes(
        "SELECT SUM(CASE WHEN il.Quantity > 0 THEN i.Total ELSE 0 END) "
        "FROM Invoice i JOIN InvoiceLine il ON il.InvoiceId = i.InvoiceId"
    )
    # Still refused: a cross join with a many-row subquery, grouped or not, keys shown or not.
    assert "sql.cross_join" in codes(
        "SELECT a.n FROM (SELECT COUNT(*) AS n FROM Track) a CROSS JOIN (SELECT GenreId FROM Genre) b"
    )
    assert "sql.cross_join" in codes(
        "SELECT a.n FROM (SELECT COUNT(*) AS n FROM Track) a "
        "CROSS JOIN (SELECT COUNT(*) AS m FROM Track GROUP BY GenreId) b"
    )
    # Still refused: aggregating a joined subquery that does not aggregate (fan-out launder).
    assert "sql.fan_out" in codes(
        "WITH j AS (SELECT i.Total AS t FROM Invoice i JOIN InvoiceLine il ON il.InvoiceId = i.InvoiceId) "
        "SELECT SUM(t) FROM j"
    )


def test_time_travel_is_refused_and_comments_are_dropped() -> None:
    with pytest.raises(SqlValidationFailed) as excinfo:
        validate_sql("SELECT Name FROM Genre AT (VERSION => 1)", CATALOG)
    assert excinfo.value.errors[0].code == "sql.forbidden"
    compiled = validate_sql("SELECT Name /* a */ FROM Genre -- */ ; DELETE FROM Genre", CATALOG).compiled.sql
    assert "/*" not in compiled and "DELETE" not in compiled


def _typed_keys_catalog():
    """A key stored as a number in one table and as text in the other, and a float key."""
    from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec

    return Catalog(
        tenant_id="typed_keys",
        tables=[
            TableSpec(
                name="account",
                columns=[
                    ColumnSpec(name="id", dtype="int"),
                    ColumnSpec(name="name", dtype="str"),
                    ColumnSpec(name="score", dtype="float"),
                    ColumnSpec(name="code", dtype="float"),
                ],
            ),
            TableSpec(
                name="event",
                columns=[
                    ColumnSpec(name="account_id", dtype="str"),
                    ColumnSpec(name="account_code", dtype="int"),
                    ColumnSpec(name="amount", dtype="float"),
                ],
            ),
        ],
        join_keys=[
            JoinKey(left_table="event", left_column="account_id", right_table="account", right_column="id"),
            JoinKey(left_table="event", left_column="account_code", right_table="account", right_column="code"),
        ],
    )


@pytest.mark.parametrize(
    "on",
    [
        "CAST(a.id AS VARCHAR) = e.account_id",
        "a.id = CAST(e.account_id AS INTEGER)",
        "TRY_CAST(e.account_id AS BIGINT) = a.id",
        "e.account_id = a.id::TEXT",
    ],
)
def test_a_key_compared_through_a_cast_is_that_key(on: str) -> None:
    catalog = _typed_keys_catalog()
    # COUNT(*) per account counts event rows: the cast join is still to-one from event.
    validate_sql(f"SELECT a.name, COUNT(*) FROM account a JOIN event e ON {on} GROUP BY a.name", catalog)
    with pytest.raises(SqlValidationFailed) as info:  # the one side summed over the many side
        validate_sql(f"SELECT SUM(a.score) FROM account a JOIN event e ON {on}", catalog)
    assert {e.code for e in info.value.errors} == {"sql.fan_out"}


@pytest.mark.parametrize(
    "on",
    [
        "CAST(a.code AS INTEGER) = e.account_code",  # rounding a float key joins other rows
        "CAST(e.account_id AS DATE) = a.id",  # not an integer or text type
        "CAST(a.name AS VARCHAR) = e.account_id",  # a cast does not approve another column
        "CAST(a.id AS INTEGER) = e.account_id",  # a 64-bit key cast to 32 bits can wrap
    ],
)
def test_a_cast_that_changes_the_key_is_not_that_key(on: str) -> None:
    catalog = _typed_keys_catalog()
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(f"SELECT a.name, e.amount FROM account a JOIN event e ON {on}", catalog)
    assert {e.code for e in info.value.errors} & {"sql.join", "sql.join_not_allowed", "sql.join_cast"}
    # The same key compared as stored is fine.
    validate_sql("SELECT a.name, e.amount FROM account a JOIN event e ON a.code = e.account_code", catalog)


def _text_parent_catalog():
    """The one side's key is text, the many side's a number."""
    from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec

    return Catalog(
        tenant_id="text_parent",
        tables=[
            TableSpec(name="account", columns=[ColumnSpec(name="id", dtype="str"), ColumnSpec(name="name", dtype="str")]),
            TableSpec(
                name="event",
                columns=[ColumnSpec(name="account_id", dtype="int"), ColumnSpec(name="amount", dtype="float")],
            ),
        ],
        join_keys=[JoinKey(left_table="event", left_column="account_id", right_table="account", right_column="id")],
    )


def test_text_read_as_an_integer_is_the_key_only_on_the_many_side() -> None:
    catalog = _text_parent_catalog()
    # Read as integers, the one side's '01' and '1' (or '1.5' and '2') become one key: each event
    # would join both accounts and the sum would count it twice.
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql("SELECT SUM(e.amount) FROM event e JOIN account a ON e.account_id = CAST(a.id AS INTEGER)", catalog)
    assert {e.code for e in info.value.errors} == {"sql.join_cast"}
    assert "write the number side as text" in info.value.errors[0].message
    # The number written as text keeps every key apart.
    validate_sql("SELECT SUM(e.amount) FROM event e JOIN account a ON CAST(e.account_id AS VARCHAR) = a.id", catalog)


@pytest.mark.parametrize(
    ("on", "ref_dtype"),
    [
        ("e.account_id = a.id", "int"),  # no cast: the engine reads the text one side as a number
        ("CAST(e.account_id AS INTEGER) = a.id", "str"),  # the many side read as a number, so the one side too
        ("TRY_CAST(e.account_id AS BIGINT) = a.id", "str"),
    ],
)
def test_a_text_one_side_is_never_read_as_a_number(on: str, ref_dtype: str) -> None:
    import duckdb

    from secure_query.kernel.catalog import ColumnSpec

    catalog = _text_parent_catalog()
    event = catalog.tables[1].model_copy(
        update={"columns": [ColumnSpec(name="account_id", dtype=ref_dtype), ColumnSpec(name="amount", dtype="float")]}
    )
    catalog = catalog.model_copy(update={"tables": [catalog.tables[0], event]})
    sql = f"SELECT SUM(e.amount) FROM event e JOIN account a ON {on}"
    con = duckdb.connect()
    con.execute("CREATE TABLE account (id VARCHAR, name VARCHAR)")
    con.execute("INSERT INTO account VALUES ('1', 'one'), ('01', 'another')")
    con.execute(f"CREATE TABLE event (account_id {'BIGINT' if ref_dtype == 'int' else 'VARCHAR'}, amount DOUBLE)")
    con.execute("INSERT INTO event VALUES (1, 10.0)")
    assert con.execute(sql).fetchall() == [(20.0,)]  # '1' and '01' read as one key: the event counted twice
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, catalog)
    assert {e.code for e in info.value.errors} == {"sql.join_cast"}


@pytest.mark.parametrize(
    ("dialect", "on"),
    [
        ("postgres", "CAST(a.id AS VARCHAR(1)) = e.account_id"),  # cuts 1234 to '1'
        ("postgres", "CAST(a.id AS CHAR) = e.account_id"),  # CHAR is CHAR(1) in Postgres
        ("postgres", "a.id = CAST(e.account_id AS BIT)"),
        ("databricks", "a.id = e.account_id::int8"),  # TINYINT in Databricks
    ],
)
def test_a_cast_that_cuts_values_is_not_the_key(dialect: str, on: str) -> None:
    catalog = _typed_keys_catalog().model_copy(update={"sql_dialect": dialect})
    with pytest.raises(SqlValidationFailed):
        validate_sql(f"SELECT a.name, e.amount FROM account a JOIN event e ON {on}", catalog)
    validate_sql("SELECT a.name, e.amount FROM account a JOIN event e ON CAST(a.id AS VARCHAR) = e.account_id", catalog)


LAST_LINE = "FROM InvoiceLine QUALIFY ROW_NUMBER() OVER (PARTITION BY InvoiceId ORDER BY InvoiceLineId DESC) = 1"
BEST_CITY = """FROM Invoice GROUP BY BillingCountry, BillingCity
    QUALIFY RANK() OVER (PARTITION BY BillingCountry ORDER BY SUM(Total) DESC) = 1"""


@pytest.mark.parametrize("dialect", ["postgres", "databricks"])
@pytest.mark.parametrize(
    "sql",
    [
        f"SELECT InvoiceId {LAST_LINE}",  # the table has more rows than the kernel's limit
        f"SELECT InvoiceId {LAST_LINE} ORDER BY UnitPrice DESC, InvoiceLineId LIMIT 7 OFFSET 3",
        f"SELECT DISTINCT UnitPrice {LAST_LINE}",
        f"SELECT BillingCity, ROUND(SUM(Total), 2) AS Total {BEST_CITY}",
        f"SELECT BillingCity, ROUND(SUM(Total), 2) AS s {BEST_CITY} ORDER BY s / COUNT(*) DESC, 1 LIMIT 4",
        f"WITH b AS (SELECT BillingCity, BillingCountry AS kept {BEST_CITY}) SELECT COUNT(*), MAX(kept) FROM b",
        f"""WITH b AS (SELECT InvoiceId {LAST_LINE} ORDER BY InvoiceId LIMIT 9)
            SELECT InvoiceId FROM b QUALIFY RANK() OVER (ORDER BY InvoiceId DESC) < 3""",
        """SELECT InvoiceId, DATE_TRUNC('month', InvoiceDate) AS InvoiceDate FROM Invoice
            QUALIFY ROW_NUMBER() OVER (PARTITION BY Invoice.InvoiceDate ORDER BY InvoiceId) = 1""",
    ],
)
def test_qualify_keeps_its_meaning_on_an_engine_that_lacks_it(sql: str, dialect: str) -> None:
    """On Postgres the limit cut rows before the filter. Databricks takes no total in QUALIFY."""
    import duckdb
    import sqlglot

    from tests.conftest import CHINOOK_DB

    if not CHINOOK_DB.exists():
        pytest.skip("Chinook DuckDB missing; run load_chinook")
    con = duckdb.connect(str(CHINOOK_DB), read_only=True)
    served = validate_sql(sql, CATALOG.model_copy(update={"sql_dialect": dialect, "max_limit": 1000})).compiled.sql
    assert ("QUALIFY" in served) == (dialect == "databricks" and "GROUP BY" not in sql)
    assert bool(parse_one(served, read=dialect).args.get("order")) == sql.endswith(("LIMIT 4", "OFFSET 3"))
    written, kept = (con.execute(q).fetchall() for q in (sql, sqlglot.transpile(served, read=dialect, write="duckdb")[0]))
    assert kept == written if sql.endswith(("LIMIT 4", "OFFSET 3")) else sorted(kept) == sorted(written)


def test_tie_check_counts_the_rows_a_limit_left_out_that_rank_the_same() -> None:
    """PLAN P25: the rows past an answer's own LIMIT with its last row's sort values, counted
    exactly up to TIE_LOOKAHEAD. Nothing runs where nothing can have been cut."""
    import duckdb

    from secure_query.kernel.limits import TIE_LOOKAHEAD, tied_past_limit
    from tests.conftest import CHINOOK_DB

    if not CHINOOK_DB.exists():
        pytest.skip("Chinook DuckDB missing; run load_chinook")
    con = duckdb.connect(str(CHINOOK_DB), read_only=True)
    ran: list[str] = []

    def run(check):
        ran.append(check.sql)
        return con.execute(check.sql).fetchall()

    def tied(sql: str) -> int:
        compiled = validate_sql(sql, CATALOG).compiled
        return tied_past_limit(compiled, CATALOG.sql_dialect, len(con.execute(compiled.sql).fetchall()), run)

    by_count = "SELECT BillingCountry FROM Invoice GROUP BY BillingCountry ORDER BY COUNT(*) DESC LIMIT {}"
    assert tied(by_count.format(3)) == 1  # Brazil is shown; France has as many invoices
    assert tied(by_count.format(2)) == 0
    assert tied("SELECT BillingCountry, COUNT(*) FROM Invoice GROUP BY BillingCountry ORDER BY 2 LIMIT 1") == 14
    assert tied("SELECT Name FROM Track ORDER BY MediaTypeId LIMIT 1") == TIE_LOOKAHEAD
    assert len(ran) == 4
    for nothing_cut in (
        "SELECT BillingCountry FROM Invoice GROUP BY BillingCountry ORDER BY COUNT(*) DESC",  # the kernel's LIMIT
        "SELECT BillingCountry FROM Invoice LIMIT 2",  # no sort of its own
        "SELECT DISTINCT BillingCountry FROM Invoice ORDER BY BillingCountry LIMIT 2",  # added columns change the rows
        by_count.format(100),  # fewer rows than the LIMIT
    ):
        assert tied(nothing_cut) == 0
    assert len(ran) == 4


def test_tie_check_sorts_by_the_querys_own_terms_in_every_dialect() -> None:
    """The kernel's tie-breakers render as `1 NULLS LAST` on Databricks; the check drops them."""
    from secure_query.kernel.limits import tied_past_limit

    catalog = CATALOG.model_copy(update={"sql_dialect": "databricks"})
    sql = "SELECT BillingCountry FROM Invoice GROUP BY BillingCountry ORDER BY COUNT(*) DESC LIMIT 3"
    compiled = validate_sql(sql, catalog).compiled
    assert "1 NULLS LAST" in compiled.sql
    checks: list[str] = []

    def run(check):
        checks.append(check.sql)
        return [("USA", 91), ("Canada", 56), ("Brazil", 35), ("France", 35), ("Germany", 28)]

    assert tied_past_limit(compiled, "databricks", 3, run) == 1
    assert checks[0].endswith("ORDER BY COUNT(*) DESC LIMIT 103") and "AS tie_key_0" in checks[0]
    unreadable = compiled.__class__(sql="SELECT (( FROM", plan_hash="x", sql_hash="x")
    assert tied_past_limit(unreadable, "databricks", 1, run) == 0 and len(checks) == 1  # the answer stands


def test_fetch_first_is_the_limit_it_means() -> None:
    """Regression: FETCH FIRST 3 ROWS ONLY was dropped, and the answer had the kernel's 1,000 rows."""
    query = "SELECT Name FROM Genre ORDER BY Name {}"
    limited = validate_sql(query.format("LIMIT 3"), CATALOG)
    for written in ("FETCH FIRST 3 ROWS ONLY", "FETCH NEXT 3 ROWS ONLY"):
        fetched = validate_sql(query.format(written), CATALOG)
        assert fetched.compiled.sql == limited.compiled.sql and fetched.limit == 3 and fetched.compiled.row_cap is None
    assert validate_sql(query.format("FETCH FIRST ROW ONLY"), CATALOG).limit == 1
    assert validate_sql(query.format("FETCH FIRST 5000 ROWS ONLY"), CATALOG).compiled.row_cap == CATALOG.max_limit
    for more in ("FETCH FIRST 3 ROWS WITH TIES", "FETCH FIRST 3 PERCENT ROWS ONLY"):  # not what LIMIT 3 returns
        assert "sql.limit" in codes(query.format(more))
    assert "LIMIT 3)" in validate_sql(
        "SELECT COUNT(*) FROM Track WHERE GenreId IN (SELECT GenreId FROM Genre ORDER BY Name FETCH FIRST 3 ROWS ONLY)", CATALOG
    ).compiled.sql


@pytest.mark.parametrize(
    ("sql", "headings"),
    [
        ("SELECT COUNT(*) FROM Invoice", ["count"]),
        ("SELECT BillingCountry, SUM(Total) FROM Invoice GROUP BY BillingCountry", ["billingcountry", "sum_total"]),
        ("SELECT ROUND(AVG(Total), 2), COUNT(*), COUNT(*) FROM Invoice", ["avg_total", "count", "count_2"]),
        ("SELECT SUM(Total) / COUNT(*) FROM Invoice", ["result"]),  # an average, so not "sum_total"
        ("SELECT COUNT(*) FROM Invoice UNION ALL SELECT COUNT(*) FROM Customer", ["count"]),
        ("SELECT COUNT(*) AS invoices, COUNT(*) FROM Invoice", ["invoices", "count"]),
        # `count` is a column of the inner query, and ORDER BY means that column
        ("SELECT COUNT(*) FROM (SELECT BillingCountry AS count FROM Invoice) s GROUP BY count ORDER BY count", ["count_2"]),
    ],
)
def test_a_computed_column_gets_a_heading_a_person_can_read(sql: str, headings: list[str]) -> None:
    """The parser's stand-in was `_col_0`, on a quarter of the answers (PLAN 18.4)."""
    assert parse_one(validate_sql(sql, CATALOG).compiled.sql, read="duckdb").named_selects == headings


def test_a_query_that_reads_no_table_is_no_crash() -> None:
    assert validate_sql("SELECT COUNT(*) AS n", CATALOG).tables == frozenset()
