"""What the product runs means what the model wrote (PLAN 17.1).

The kernel and the planner rewrite every query: names are resolved, LIKE ignores case, a limit is
imposed, sort ties are broken. No benchmark question asked what "does not contain" returns, so a
rewrite that dropped the NOT of NOT LIKE went unseen: both readings were inverted alike, and agreed.
Each statement here runs as written on DuckDB and through ask() with the model's reply mocked, and
must return the same rows. They are SQL shapes, not questions; add one when a rewrite is added.
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from secure_query.api.service import ask
from secure_query.auth import Principal
from secure_query.engine.runtime import runtime_config
from secure_query.planner import MockLLMClient
from tests.conftest import CHINOOK_DB, requires_chinook

CONDITIONS = {
    "Artist": """
        Name NOT ILIKE '%the%' | Name NOT LIKE '%zz%' | NOT Name ILIKE '%the%' | NOT Name NOT ILIKE '%the%'
        LOWER(Name) NOT LIKE '%the%' | Name ILIKE '%!%%' ESCAPE '!' | Name NOT ILIKE '%!%%' ESCAPE '!'
        Name !~ 'A.*' | Name NOT SIMILAR TO 'A.*' | NOT Name GLOB 'A*' | NOT starts_with(Name, 'A')
        NOT regexp_matches(Name, '^A') | NOT contains(Name, 'the') | Name NOT BETWEEN 'B' AND 'M'
        Name NOT IN ('AC/DC', 'Accept') | NOT Name = 'AC/DC' | NOT (Name ILIKE '%a%' OR LENGTH(Name) > 5)
        LENGTH(Name) > 10 AND Name NOT ILIKE '%a%' OR Name = 'AC/DC'
    """,
    "Track": """
        Composer IS NULL | Composer IS NOT NULL | NOT (Composer IS NOT NULL) | Composer <> 'AC/DC'
        Composer IS DISTINCT FROM 'AC/DC' | NOT (Composer IS DISTINCT FROM 'AC/DC') | GenreId NOT IN (1, 2, NULL)
        Composer NOT ILIKE '%a%' OR Composer IS NULL | (Composer NOT ILIKE '%a%') IS NOT TRUE
        (Composer ILIKE '%a%') IS FALSE | (Composer ILIKE '%a%') IS NOT FALSE | -Milliseconds < -300000
        Milliseconds NOT BETWEEN 200000 AND 300000 | NOT Milliseconds > 200000 | Milliseconds // 1000 = 200
        Milliseconds / 1000 = 200 | Milliseconds % 2 = 0
    """,
    "Invoice": """
        InvoiceDate NOT BETWEEN DATE '2010-01-01' AND DATE '2010-06-30' | NOT EXTRACT(YEAR FROM InvoiceDate) = 2010
        InvoiceDate - INTERVAL '1 month' > DATE '2013-10-01' | NOT Total = ANY (SELECT MAX(Total) FROM Invoice GROUP BY BillingCountry)
        Total <> ALL (SELECT MAX(Total) FROM Invoice GROUP BY BillingCountry) | Total::INT = 6 | NOT NOT Total > 5
    """,
    "Customer": """
        CustomerId NOT IN (SELECT CustomerId FROM Invoice WHERE Total > 10) | State = NULL
        NOT EXISTS (SELECT 1 FROM Invoice i WHERE i.CustomerId = Customer.CustomerId AND i.Total > 10)
        Country = 'USA' OR Country = 'Canada' AND City = 'Toronto' | (Country, City) NOT IN (('USA', 'Boston'))
        CASE WHEN Country = 'USA' THEN FALSE ELSE TRUE END
    """,
}
QUERIES = """
SELECT TrackId FROM Track ORDER BY TrackId FETCH FIRST 3 ROWS ONLY
SELECT TrackId FROM Track ORDER BY TrackId LIMIT 5 OFFSET 3
SELECT TrackId, Composer FROM Track ORDER BY Composer NULLS FIRST, TrackId LIMIT 5
SELECT DISTINCT ON (BillingCountry) BillingCountry, Total FROM Invoice ORDER BY BillingCountry, Total DESC, InvoiceId
SELECT InvoiceId, Total FROM Invoice QUALIFY ROW_NUMBER() OVER (PARTITION BY BillingCountry ORDER BY Total DESC, InvoiceId) = 1
SELECT InvoiceId, Total FROM Invoice ORDER BY 2 DESC, 1 LIMIT 5
SELECT SUM(Milliseconds) / COUNT(*), SUM(Milliseconds) // COUNT(*), SUM(Milliseconds) % 7 FROM Track
SELECT SUM(Total) - (SUM(Total) - 5), SUM(Total) / (COUNT(*) / 2) FROM Invoice
SELECT COUNT(*) FILTER (WHERE NOT Total > 5), SUM(CASE WHEN BillingCountry NOT ILIKE '%a%' THEN 1 ELSE 0 END) FROM Invoice
SELECT COUNT(DISTINCT BillingCountry), COUNT(BillingState), COUNT(*), SUM(DISTINCT Total) FROM Invoice
SELECT PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY Total DESC), MEDIAN(Total), STDDEV_POP(Total) FROM Invoice
SELECT STRING_AGG(Name, '|' ORDER BY Name DESC) FROM Genre
SELECT BillingCountry FROM Invoice GROUP BY BillingCountry HAVING NOT COUNT(*) > 10
SELECT BillingCountry FROM Invoice GROUP BY BillingCountry HAVING MAX(BillingCity) NOT ILIKE '%a%'
SELECT BillingCountry, BillingCity, SUM(Total) FROM Invoice GROUP BY ROLLUP (BillingCountry, BillingCity)
SELECT InvoiceId, LAG(Total, 2, 0) OVER (ORDER BY InvoiceId), LAST_VALUE(BillingState IGNORE NULLS) OVER (ORDER BY InvoiceId) FROM Invoice
SELECT InvoiceId, SUM(Total) OVER (ORDER BY InvoiceId ROWS BETWEEN 2 PRECEDING AND CURRENT ROW EXCLUDE CURRENT ROW) FROM Invoice
SELECT InvoiceId, FIRST_VALUE(Total) OVER w FROM Invoice WINDOW w AS (PARTITION BY CustomerId ORDER BY InvoiceDate DESC)
SELECT InvoiceId, DATE_DIFF('day', DATE '2009-01-01', InvoiceDate), DAYOFWEEK(InvoiceDate), ISODOW(InvoiceDate) FROM Invoice
SELECT CustomerId, FirstName || ' ' || LastName, CONCAT(FirstName, State), COALESCE(State, Country), NULLIF(Country, 'USA') FROM Customer
SELECT Country FROM Customer EXCEPT SELECT BillingCountry FROM Invoice WHERE Total > 15
SELECT Country FROM Customer EXCEPT ALL SELECT Country FROM Employee
SELECT Country FROM Customer INTERSECT ALL SELECT BillingCountry FROM Invoice
SELECT COUNT(*) FROM Artist ar ANTI JOIN Album al ON al.ArtistId = ar.ArtistId
SELECT COUNT(*) FROM Artist ar LEFT JOIN Album al ON al.ArtistId = ar.ArtistId WHERE al.AlbumId IS NULL
SELECT COUNT(*) FROM Track t JOIN Genre g ON g.GenreId = t.GenreId AND g.Name NOT ILIKE '%rock%'
WITH t AS (SELECT BillingCountry c, SUM(Total) s FROM Invoice GROUP BY 1) SELECT c FROM t WHERE NOT s > 40
SELECT COUNT(*) FROM (SELECT BillingCountry AS count FROM Invoice) s GROUP BY count ORDER BY count DESC LIMIT 3
"""
STATEMENTS = [
    f"SELECT COUNT(*) FROM {table} WHERE {condition.strip()}"
    for table, block in CONDITIONS.items()
    for line in block.strip().splitlines()
    for condition in line.split(" | ")
] + QUERIES.strip().splitlines()


def _rows(rows, width: int) -> Counter:
    def cell(value):
        try:
            return f"{float(value):.6g}"
        except (TypeError, ValueError):
            return str(value)

    return Counter(tuple(cell(value) for value in row[:width]) for row in rows)  # a ranking measure may be added


@requires_chinook
@pytest.mark.parametrize("sql", STATEMENTS)
def test_the_query_served_returns_what_the_query_written_returns(sql: str, monkeypatch) -> None:
    duckdb = pytest.importorskip("duckdb")
    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    with duckdb.connect(str(CHINOOK_DB), read_only=True) as con:
        written = con.execute(sql).fetchall()
    config = runtime_config()
    out = ask("What does this return?", principal=Principal(principal_id="alice", tenant_id="chinook"), config=config,
              catalog=config.catalog, client=MockLLMClient([json.dumps({"sql": sql})]))
    assert out.status == "ok", out.clarify_message
    width = len(written[0]) if written else 0
    assert _rows(out.rows, width) == _rows(written, width), out.sql
