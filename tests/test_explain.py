"""Tests for plain-English plan rendering."""

from __future__ import annotations

from uuid import UUID

from secure_query.demo.chinook import sample_catalog
from secure_query.demo.lqp import LQP
from secure_query.kernel.catalog import Catalog, ColumnSpec, JoinKey, TableSpec
from secure_query.kernel.explain import explain_difference, explain_plan
from secure_query.kernel.logical_plan import (
    Aggregation,
    Between,
    ColumnRef,
    In,
    IsNull,
    Join,
    JoinCondition,
    Like,
    LiteralValue,
    LogicalPlan,
)
from secure_query.kernel.sql_validate import validate_sql

PLAN_ID = UUID("12345678-1234-1234-1234-123456789abc")


def _catalog() -> Catalog:
    return Catalog(
        tenant_id="t1",
        max_limit=100,
        tables=[
            TableSpec(
                name="invoices",
                columns=[
                    ColumnSpec(name="invoice_id", dtype="int"),
                    ColumnSpec(name="customer_id", dtype="int"),
                    ColumnSpec(name="total", dtype="float"),
                    ColumnSpec(name="invoiced_at", dtype="datetime"),
                ],
            ),
            TableSpec(
                name="customers",
                columns=[
                    ColumnSpec(name="customer_id", dtype="int"),
                    ColumnSpec(name="country", dtype="str"),
                    ColumnSpec(name="email", dtype="str", pii_risk="high"),
                ],
            ),
        ],
        join_keys=[
            JoinKey(
                left_table="invoices",
                left_column="customer_id",
                right_table="customers",
                right_column="customer_id",
            )
        ],
    )


def test_explains_source_filter_and_limit() -> None:
    plan = (
        LQP.filter_and_list(table="customers")
        .filter("customers.country", "eq", "USA")
        .limit(20)
        .build()
    )
    text = explain_plan(plan, _catalog())
    assert "Reads customers." in text
    assert "customers.country is 'USA'" in text
    assert "Returns at most 20 rows." in text


def test_list_intent_names_returned_columns_and_omits_pii() -> None:
    plan = LQP.filter_and_list(table="customers").limit(5).build()
    text = explain_plan(plan, _catalog())
    assert "country" in text
    assert "email" not in text


def test_aggregate_states_the_grain_it_averages_over() -> None:
    """The wrong-grain error is only visible if we say what is averaged over."""
    plan = LogicalPlan(
        plan_id=PLAN_ID,
        source="invoices",
        joins=[
            Join(
                right_table="customers",
                conditions=[
                    JoinCondition(
                        left=ColumnRef(table_id="invoices", column_id="customer_id"),
                        right=ColumnRef(table_id="customers", column_id="customer_id"),
                    )
                ],
            )
        ],
        aggregations=[
            Aggregation(
                fn="avg",
                column=ColumnRef(table_id="invoices", column_id="total"),
                alias="avg_revenue",
            )
        ],
        limit=10,
    )
    text = explain_plan(plan, _catalog())
    assert "average of invoices.total" in text
    assert "computed across invoices rows" in text
    assert "Returns a single row" in text


def test_group_by_reports_one_row_per_key() -> None:
    plan = (
        LQP.aggregate(table="invoices")
        .join("customers", on=[("invoices.customer_id", "customers.customer_id")])
        .group_by_columns(["customers.country"])
        .agg("sum", "invoices.total", alias="revenue")
        .order_by("revenue", direction="desc")
        .limit(10)
        .build()
    )
    text = explain_plan(plan, _catalog())
    assert "Returns one row per customers.country." in text
    assert "Sorted by revenue (highest first)." in text
    assert "matched to customers where" in text


def test_time_bucket_and_count_star() -> None:
    plan = (
        LQP.aggregate(table="invoices")
        .group_by_time("invoices.invoiced_at", grain="month")
        .agg("count", None, alias="n")
        .limit(12)
        .build()
    )
    text = explain_plan(plan, _catalog())
    assert "number of rows in invoices" in text
    assert "month of invoices.invoiced_at" in text


def test_explains_without_a_catalog() -> None:
    plan = LQP.filter_and_list(table="customers").limit(5).build()
    assert "Reads customers." in explain_plan(plan)


def test_between_and_in_filters_read_naturally() -> None:
    plan = LogicalPlan(
        plan_id=PLAN_ID,
        source="invoices",
        filters=[
            Between(
                column=ColumnRef(table_id="invoices", column_id="total"),
                low=LiteralValue(type="integer", value=10),
                high=LiteralValue(type="integer", value=100),
            ),
            In(
                column=ColumnRef(table_id="invoices", column_id="customer_id"),
                values=[LiteralValue(type="integer", value=v) for v in (1, 2, 3)],
            ),
        ],
        limit=5,
    )
    text = explain_plan(plan, _catalog())
    assert "invoices.total is between 10 and 100" in text
    assert "invoices.customer_id is one of 1, 2 or 3" in text


def test_null_and_like_filters_read_naturally() -> None:
    plan = LogicalPlan(
        plan_id=PLAN_ID,
        source="customers",
        filters=[
            IsNull(column=ColumnRef(table_id="customers", column_id="country")),
            Like(
                column=ColumnRef(table_id="customers", column_id="country"),
                pattern=LiteralValue(type="string", value="U%"),
            ),
        ],
        limit=5,
    )
    text = explain_plan(plan, _catalog())
    assert "customers.country is empty" in text
    assert "matches the pattern 'U%'" in text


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
