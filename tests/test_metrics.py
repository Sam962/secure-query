"""Tests for approved metrics as catalog data."""


import duckdb
import pytest
from pydantic import ValidationError

from secure_query.demo.chinook import chinook_metrics, sample_catalog
from secure_query.kernel.catalog import Catalog
from secure_query.kernel.metrics import metric_query, metric_tables
from secure_query.kernel.sql_validate import validate_sql
from tests.conftest import requires_chinook

_DB = "data/chinook.duckdb"


def _sql(metric_id: str) -> str:
    """The query the metric stands for, through the checks every query passes."""
    catalog = sample_catalog()
    metric = next(m for m in catalog.metrics if m.id == metric_id)
    return validate_sql(metric_query(metric, "duckdb").sql("duckdb"), catalog).compiled.sql


def _tiny_catalog(**updates) -> dict:
    """Minimal catalog JSON with one table, to build catalogs from data."""
    data = {
        "tenant_id": "t",
        "tables": [
            {
                "name": "Orders",
                "columns": [
                    {"name": "Amount", "dtype": "float"},
                    {"name": "CustomerId", "dtype": "int"},
                ],
            }
        ],
    }
    data.update(updates)
    return data


def test_chinook_metrics_live_on_catalog() -> None:
    catalog = sample_catalog()
    assert [m.id for m in catalog.metrics] == [m.id for m in chinook_metrics()]
    assert catalog.metric_ids == [m.id for m in chinook_metrics()]


def test_metrics_load_from_catalog_json() -> None:
    catalog = Catalog.model_validate(
        _tiny_catalog(
            metrics=[
                {
                    "id": "avg_order_value",
                    "description": "Revenue per order",
                    "kind": "ratio",
                    "source": "Orders",
                    "numerator": "sum:Orders.Amount",
                    "denominator": "count:*",
                    "unit": "USD",
                }
            ]
        )
    )
    assert catalog.metric_ids == ["avg_order_value"]
    restored = Catalog.model_validate_json(catalog.model_dump_json())
    assert restored.metrics == catalog.metrics


def test_legacy_metric_ids_rejected_with_clear_message() -> None:
    with pytest.raises(ValidationError, match="metrics"):
        Catalog.model_validate(_tiny_catalog(metric_ids=["total_revenue"]))
    assert Catalog.model_validate(_tiny_catalog(metric_ids=[])).metrics == []


@pytest.mark.parametrize(
    ("metric", "match"),
    [
        ({"source": "Orders", "aggregations": ["sum:Orders.Missing:x"]}, "does not validate"),
        ({"source": "Nope", "aggregations": ["count:*:x"]}, "not in catalog"),
        ({"source": "Orders", "aggregations": ["sum:Orders.Amount"]}, "bad aggregation"),
        ({"source": "Orders", "kind": "ratio", "numerator": "sum:Orders.Amount"}, "denominator"),
        ({"source": "Orders", "aggregations": ["median:Orders.Amount:x"]}, "the function is one of"),
        ({"source": "Orders", "aggregations": ["sum:*:x"]}, "only count takes"),
    ],
)
def test_bad_metric_definitions_fail_at_load(metric: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        Catalog.model_validate(
            _tiny_catalog(metrics=[{"id": "m", "description": "d", **metric}])
        )


def test_duplicate_metric_ids_rejected() -> None:
    metric = {"id": "m", "description": "d", "source": "Orders", "aggregations": ["count:*:n"]}
    with pytest.raises(ValidationError, match="duplicate"):
        Catalog.model_validate(_tiny_catalog(metrics=[metric, metric]))


@requires_chinook
@pytest.mark.parametrize(
    ("metric_id", "reference"),
    [
        ("total_revenue", "SELECT SUM(Total) FROM Invoice"),
        ("employee_count", "SELECT COUNT(*) FROM Employee"),
        ("line_item_revenue", "SELECT SUM(UnitPrice * Quantity) FROM InvoiceLine"),
        ("revenue_by_country", "SELECT Country, SUM(Total) FROM Invoice JOIN Customer USING (CustomerId) GROUP BY 1"),
        ("avg_revenue_per_customer", "SELECT SUM(Total), COUNT(DISTINCT CustomerId) FROM Invoice"),
    ],
)
def test_a_metric_stands_for_the_query_its_owner_means(metric_id: str, reference: str) -> None:
    con = duckdb.connect(_DB, read_only=True)
    got, want = (sorted(con.execute(sql).fetchall()) for sql in (_sql(metric_id), reference))
    assert [pytest.approx(row) for row in want] == got


def test_every_table_a_metric_reads_decides_who_sees_it() -> None:
    metrics = {m.id: metric_tables(m) for m in sample_catalog().metrics}
    assert metrics["avg_revenue_per_customer"] == metrics["total_revenue"] == {"Invoice"}
    assert metrics["revenue_by_genre"] == {"InvoiceLine", "Track", "Genre"}
    assert metrics["line_item_revenue"] == {"InvoiceLine"}


def test_a_metric_that_adds_rows_up_twice_does_not_load() -> None:
    data = sample_catalog().model_dump(mode="json")
    data["metrics"] = [
        {
            "id": "m", "description": "d", "source": "Invoice", "aggregations": ["sum:Invoice.Total:x"],
            "joins": ["Invoice:InvoiceLine:Invoice.InvoiceId=InvoiceLine.InvoiceId"],
        }
    ]  # fmt: skip
    with pytest.raises(ValidationError, match="sql.fan_out"):
        Catalog.model_validate(data)


def test_a_catalog_saved_with_the_retired_metric_fields_still_loads() -> None:
    metric = {"id": "m", "description": "d", "source": "Orders", "aggregations": ["count:*:n"]}
    saved = _tiny_catalog(metrics=[{**metric, "builder_id": None, "tables": []}])
    assert Catalog.model_validate(saved).metric_ids == ["m"]
    for used in ({"builder_id": "x"}, {"kind": "builtin"}, {"tables": ["Other"]}):
        with pytest.raises(ValidationError, match="no longer supported|remove the field"):
            Catalog.model_validate(_tiny_catalog(metrics=[{**metric, **used}]))
