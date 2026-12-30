from datetime import date

import pytest
from pydantic import TypeAdapter, ValidationError

from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.catalog import Catalog, JoinKey
from secure_query.kernel.errors import SqlValidationFailed
from secure_query.kernel.filters import (
    Between,
    ColumnRef,
    Eq,
    Filter,
    In,
    LiteralValue,
    NotIn,
)
from secure_query.kernel.sql_validate import validate_sql

# --- LiteralValue type enforcement ---


def test_literal_value_type_mismatch_rejected() -> None:
    # Structured outputs send literals as strings: a numeric string is coerced by
    # `type`, anything else is still rejected.
    assert LiteralValue(type="integer", value="2024").value == 2024
    for kind, bad in (("integer", "abc"), ("float", "x1"), ("boolean", "yes"), ("integer", "1.5")):
        with pytest.raises(ValidationError):
            LiteralValue(type=kind, value=bad)


def test_literal_value_correct_type_accepted() -> None:
    value = LiteralValue(type="integer", value=2024)
    assert value.value == 2024


def test_literal_value_boolean_not_accepted_as_integer() -> None:
    with pytest.raises(ValidationError):
        LiteralValue(type="integer", value=True)


def test_literal_value_date_accepted() -> None:
    val = LiteralValue(type="date", value=date(2024, 1, 1))
    assert val.value == date(2024, 1, 1)


# --- extra="forbid" enforcement ---


def test_extra_fields_rejected_on_column_ref() -> None:
    with pytest.raises(ValidationError):
        ColumnRef(table_id="airports", column_id="state", bogus="oops")  # type: ignore[call-arg]



# --- frozen=True enforcement ---


def test_frozen_rejects_mutation_on_column_ref() -> None:
    ref = ColumnRef(table_id="airports", column_id="state")
    with pytest.raises(ValidationError):
        ref.table_id = "other"



# --- Filter discriminated union ---


def test_filter_discriminated_union_deserializes_correct_variant() -> None:
    adapter: TypeAdapter[Filter] = TypeAdapter(Filter)
    raw = {
        "op": "eq",
        "column": {"table_id": "airports", "column_id": "state"},
        "value": {"type": "string", "value": "CA"},
    }
    result = adapter.validate_python(raw)
    assert isinstance(result, Eq)
    assert result.column.column_id == "state"


def test_filter_discriminated_union_rejects_unknown_op() -> None:
    adapter: TypeAdapter[Filter] = TypeAdapter(Filter)
    with pytest.raises(ValidationError):
        adapter.validate_python(
            {
                "op": "regex",
                "column": {"table_id": "airports", "column_id": "state"},
                "pattern": "foo",
            }
        )


# --- Between low <= high ---


def test_between_low_greater_than_high_rejected() -> None:
    col = ColumnRef(table_id="enplanements", column_id="ayear")
    with pytest.raises(ValidationError):
        Between(
            column=col,
            low=LiteralValue(type="integer", value=2024),
            high=LiteralValue(type="integer", value=2020),
        )


def test_between_equal_bounds_accepted() -> None:
    col = ColumnRef(table_id="enplanements", column_id="ayear")
    f = Between(
        column=col,
        low=LiteralValue(type="integer", value=2024),
        high=LiteralValue(type="integer", value=2024),
    )
    assert f.low.value == f.high.value


# --- In / NotIn empty values ---


def test_in_empty_values_rejected() -> None:
    col = ColumnRef(table_id="airports", column_id="state")
    with pytest.raises(ValidationError):
        In(column=col, values=[])


def test_not_in_empty_values_rejected() -> None:
    col = ColumnRef(table_id="airports", column_id="state")
    with pytest.raises(ValidationError):
        NotIn(column=col, values=[])


def test_in_with_values_accepted() -> None:
    col = ColumnRef(table_id="airports", column_id="state")
    f = In(column=col, values=[LiteralValue(type="string", value="CA")])
    assert len(f.values) == 1


# --- Filters in the query that runs ---


def _where(column: str, op: str, **value) -> str:
    raw = {"op": op, "column": {"table_id": "Invoice", "column_id": column}, **value}
    filt = TypeAdapter(Filter).validate_python(raw)
    sql = validate_sql("SELECT COUNT(*) AS n FROM Invoice", sample_catalog(), row_filters=(filt,)).compiled.sql
    return sql.split(" WHERE ")[1].split(")")[0] if op not in ("in", "not_in") else sql.split(" WHERE ")[1]


def _v(kind: str, value: object) -> dict:
    return {"type": kind, "value": value}


@pytest.mark.parametrize(
    ("column", "op", "value", "said"),
    [
        ("Total", "eq", {"value": _v("float", 5)}, '"_rf_row"."Total" = 5.0'),
        ("Total", "ne", {"value": _v("integer", 5)}, '"_rf_row"."Total" <> 5'),
        ("Total", "lt", {"value": _v("integer", 5)}, '"_rf_row"."Total" < 5'),
        ("Total", "lte", {"value": _v("integer", 5)}, '"_rf_row"."Total" <= 5'),
        ("Total", "gt", {"value": _v("integer", 5)}, '"_rf_row"."Total" > 5'),
        ("Total", "gte", {"value": _v("integer", 5)}, '"_rf_row"."Total" >= 5'),
        ("BillingCountry", "in", {"values": [_v("string", "US"), _v("string", "CA")]}, "\"BillingCountry\" IN ('US', 'CA')"),
        ("BillingCountry", "not_in", {"values": [_v("string", "US")]}, "NOT \"_rf_row\".\"BillingCountry\" IN ('US')"),
        ("Total", "between", {"low": _v("integer", 1), "high": _v("integer", 2)}, '"_rf_row"."Total" BETWEEN 1 AND 2'),
        ("BillingCountry", "is_null", {}, '"_rf_row"."BillingCountry" IS NULL'),
        ("BillingCountry", "not_null", {}, 'NOT "_rf_row"."BillingCountry" IS NULL'),
        ("BillingCountry", "like", {"pattern": _v("string", "O'%")}, "\"_rf_row\".\"BillingCountry\" LIKE 'O''%'"),
        ("InvoiceDate", "gte", {"value": _v("date", "2024-01-31")}, "\"InvoiceDate\" >= CAST('2024-01-31' AS DATE"),
        ("InvoiceDate", "lt", {"value": _v("datetime", "2024-01-31T10:00:00")}, "\"InvoiceDate\" < CAST('2024-01-31T10:00:00' AS TIMESTAMP"),
    ],
)  # fmt: skip
def test_every_kind_of_row_filter_reaches_the_query(column: str, op: str, value: dict, said: str) -> None:
    assert said in _where(column, op, **value)


def test_a_row_filter_two_join_paths_reach_is_refused() -> None:
    """Fact reaches Dim through A or through B. Picking one could show the wrong rows."""
    names = ("Fact", "A", "B", "Dim")
    catalog = Catalog(
        tenant_id="t",
        tables=[{"name": n, "columns": [{"name": c, "dtype": "int"} for c in ("id", "a_id", "b_id", "v")]} for n in names],
        join_keys=[
            JoinKey(left_table=a, left_column=b, right_table=c, right_column="id")
            for a, b, c in (("Fact", "a_id", "A"), ("Fact", "b_id", "B"), ("A", "b_id", "Dim"), ("B", "b_id", "Dim"))
        ],
    )
    only = Eq(column=ColumnRef(table_id="Dim", column_id="v"), value=LiteralValue(type="integer", value=1))
    with pytest.raises(SqlValidationFailed, match="sql.row_filter_ambiguous"):
        validate_sql("SELECT SUM(v) FROM Fact", catalog, row_filters=(only,))
    assert "EXISTS" in validate_sql("SELECT SUM(v) FROM A", catalog, row_filters=(only,)).compiled.sql
