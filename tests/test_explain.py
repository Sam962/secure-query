"""What two readings disagree on, in words."""

from __future__ import annotations

from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.explain import explain_difference
from secure_query.kernel.sql_validate import validate_sql


def _difference(one: str, other: str) -> list[tuple[str, str]]:
    catalog = sample_catalog()
    return explain_difference(*(validate_sql(sql, catalog).compiled for sql in (one, other)), catalog.sql_dialect)


def test_two_readings_are_told_apart_by_what_they_do() -> None:
    """The kinds of difference seen on the dev suites, each in words that are true of both (PLAN 17.2)."""
    per_artist = "SELECT ar.Name, COUNT(al.AlbumId) FROM Artist ar {} Album al ON al.ArtistId = ar.ArtistId GROUP BY ar.Name"
    assert _difference(per_artist.format("JOIN"), per_artist.format("LEFT JOIN")) == [
        ("unmatched_rows", "Only one reading includes Artist rows that have no Album.")
    ]
    where = "SELECT COUNT(*) FROM Customer WHERE {}"
    assert _difference(where.format("Country = 'Brazil'"), where.format("Country LIKE '%Bra%'")) == [
        ("filter", "One reading requires that Country is 'Brazil'; the other requires that Country contains 'Bra'.")
    ]
    assert _difference(where.format("Country = 'Brazil' AND City = 'Rio'"), where.format("Country = 'Brazil'")) == [
        ("filter", "Only one reading requires that City is 'Rio'.")
    ]
    assert _difference("SELECT MIN(Total) FROM Invoice", "SELECT MAX(Total) FROM Invoice") == [
        ("columns", "One reading shows the lowest Total; the other shows the highest Total.")
    ]
    ranked = "SELECT BillingCountry FROM Invoice GROUP BY BillingCountry ORDER BY {} DESC LIMIT 1"
    assert _difference(ranked.format("COUNT(*)"), ranked.format("SUM(Total)")) == [
        ("ranking", "One reading ranks by the number of rows (highest first); the other ranks by the total of Total (highest first).")
    ]
    assert _difference(ranked.format("SUM(Total)"), ranked.replace("DESC", "ASC").format("SUM(Total)")) == [
        ("ranking", "One reading ranks by the total of Total (highest first); the other ranks by the total of Total (lowest first).")
    ]
    assert _difference("SELECT City FROM Customer", "SELECT DISTINCT City FROM Customer") == [
        ("duplicates", "Only one reading drops duplicate rows.")
    ]
    assert _difference(where.format("City LIKE 'Rio%'"), where.format("City LIKE '%Rio'")) == [
        ("filter", "One reading requires that City starts with 'Rio'; the other requires that City ends with 'Rio'.")
    ]
    assert _difference("SELECT COUNT(*) FROM Customer", "SELECT COUNT(*) FROM Employee") == [
        ("tables", "One reading uses Customer; the other uses Employee.")
    ]


def test_two_readings_are_never_told_apart_by_something_untrue() -> None:
    """A sentence is about both queries: what one of them does another way is not "only one"."""
    # Both show Total; one also ranks by it.
    top = _difference("SELECT Total FROM Invoice ORDER BY Total DESC LIMIT 1", "SELECT Total FROM Invoice ORDER BY InvoiceDate LIMIT 1")
    assert [kind for kind, _ in top] == ["ranking"]
    # Both test Country, one of them in a nested query.
    nested = (
        "SELECT COUNT(*) FROM Invoice i WHERE NOT EXISTS "
        "(SELECT 1 FROM Customer c WHERE c.CustomerId = i.CustomerId AND c.Country <> 'Brazil')"
    )
    joined = "SELECT COUNT(*) FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId WHERE c.Country = 'Brazil'"
    assert _difference(joined, nested) == [
        ("filter", "One reading requires that Country is 'Brazil'; the other tests Country another way.")
    ]
    # The parser keeps the NOT of NOT LIKE apart from the condition, and a test may be in a CASE.
    where = "SELECT COUNT(*) FROM Customer WHERE {}"
    assert _difference(where.format("City LIKE '%Rio%'"), where.format("City NOT LIKE '%Rio%'")) == [
        ("filter", "One reading requires that City contains 'Rio'; the other requires that City does not contain 'Rio'.")
    ]
    in_case = "SELECT COUNT(CASE WHEN Country = 'Brazil' THEN 1 END) FROM Customer"
    assert ("filter", "One reading requires that Country is 'Brazil'; the other tests Country another way.") in (
        _difference(where.format("Country = 'Brazil'"), in_case)
    )
    # Letter case under ILIKE, and what both require, are left out; each side of an OR stays together.
    assert _difference(
        where.format("City ILIKE '%rio%' AND Country = 'Brazil'"),
        where.format("City ILIKE '%Rio%' AND (Country = 'Brazil' OR State = 'RJ')"),
    ) == [("filter", "One reading requires that Country is 'Brazil'; the other requires that "
           "either Country is 'Brazil' or State is 'RJ'.")]
    # COUNT(DISTINCT City) drops the duplicates, too, and UPPER(City) still shows the city.
    counts = _difference("SELECT DISTINCT City FROM Customer", "SELECT COUNT(DISTINCT City) FROM Customer")
    assert [kind for kind, _ in counts] == ["columns"]
    assert _difference("SELECT City FROM Customer", "SELECT UPPER(City) FROM Customer") == []
    # A reading over Artist alone includes the artists without an album, too.
    kept = "SELECT ar.Name, COUNT(al.AlbumId) FROM Artist ar LEFT JOIN Album al ON al.ArtistId = ar.ArtistId GROUP BY ar.Name"
    assert "unmatched_rows" not in dict(_difference("SELECT Name FROM Artist", kept))
    # BETWEEN is the two bounds it stands for, and a query compared with itself differs in nothing.
    years = "SELECT COUNT(*) FROM Invoice WHERE Total {}"
    assert _difference(years.format("BETWEEN 1 AND 5"), years.format(">= 1 AND Total <= 5")) == []
    # Over a derived table or in a UNION a clause does not say what the answer contains.
    derived = "SELECT COUNT(*) FROM (SELECT City FROM Customer GROUP BY City HAVING COUNT(*) > 1) t"
    assert _difference("SELECT COUNT(*) FROM Customer", derived) == []
