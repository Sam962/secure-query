from decimal import Decimal
from types import SimpleNamespace

from secure_query.api.respond import (
    format_result_cell,
    format_result_value,
    format_template_answer,
    money_scale_note,
    result_column_units,
)
from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.filters import ColumnRef, Eq, LiteralValue
from secure_query.kernel.sql_validate import validate_sql


def test_binary_float_dust_rounds_to_cents() -> None:
    assert format_result_value(523.0600000000003) == 523.06
    assert format_result_value(303.9599999999999) == 303.96
    assert format_result_cell(195.09999999999994) == "195.10"


def test_usd_cell_shows_dollar_sign() -> None:
    assert format_result_cell(523.0600000000003, unit="USD") == "$523.06"


def test_real_precision_is_not_forced_to_two_decimals() -> None:
    """A genuine ratio is not money-rounded just because it is a float."""
    value = 39.473684210526
    cleaned = format_result_value(value)
    assert isinstance(cleaned, float)
    assert abs(cleaned - value) < 1e-9
    assert format_result_cell(value) != "39.47"


def test_ints_and_decimals() -> None:
    assert format_result_value(21) == 21
    assert format_result_value(Decimal("46.62")) == 46.62
    assert format_result_value(None) is None
    assert format_result_value(True) is True


def test_template_table_uses_two_decimal_money() -> None:
    result = SimpleNamespace(
        columns=["Country", "revenue"],
        rows=[("USA", 523.0600000000003), ("Canada", 303.9599999999999)],
        truncated=False,
    )
    text = format_template_answer("revenue by country", result)  # type: ignore[arg-type]
    assert "523.06" in text
    assert "303.96" in text
    assert "0000003" not in text


def test_revenue_alias_inherits_usd_and_hundreds_band() -> None:
    catalog = sample_catalog()
    sql = "SELECT c.Country, SUM(i.Total) AS revenue FROM Invoice i JOIN Customer c ON c.CustomerId = i.CustomerId GROUP BY c.Country"
    compiled = validate_sql(sql, catalog).compiled
    units = result_column_units(["Country", "revenue"], catalog=catalog, compiled=compiled)
    assert units == [None, "USD"]
    note = money_scale_note(
        ["Country", "revenue"],
        [("USA", 523.06), ("Canada", 303.96)],
        units,
    )
    assert note is not None
    assert "USD" in note
    assert "hundreds" in note
    assert "not in thousands or millions" in note

    result = SimpleNamespace(
        columns=["Country", "revenue"],
        rows=[("USA", 523.0600000000003)],
        truncated=False,
    )
    text = format_template_answer(
        "revenue by country",
        result,  # type: ignore[arg-type]
        catalog=catalog,
        compiled=compiled,
    )
    assert "revenue (USD)" in text
    assert "$523.06" in text


def test_a_unit_is_shown_only_on_an_amount_of_its_column() -> None:
    catalog = sample_catalog()
    usa = Eq(column=ColumnRef(table_id="Customer", column_id="Country"), value=LiteralValue(type="string", value="USA"))

    def units(sql: str, *filters: Eq) -> list[str | None]:
        compiled = validate_sql(sql, catalog, row_filters=filters).compiled
        return result_column_units(["c"] * sql.split(" FROM ")[0].count(" AS "), catalog=catalog, compiled=compiled)

    assert units("SELECT Total AS a, ROUND(AVG(Total), 2) AS b, COUNT(Total) AS c FROM Invoice GROUP BY Total") == ["USD", "USD", None]
    assert units("SELECT SUM(Total) / COUNT(*) AS a, SUM(Total) * 100 AS b FROM Invoice") == [None, None]
    assert units("SELECT MAX(t) AS a FROM (SELECT SUM(Total) AS t FROM Invoice GROUP BY CustomerId) s") == ["USD"]
    assert units("SELECT SUM(Total) AS a FROM Invoice", usa) == ["USD"]  # the filter puts a subquery around the table
