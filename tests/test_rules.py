"""The owner's rules (kernel/rules.py): levels, the end of the data, one formula per metric."""

from __future__ import annotations

import json
from datetime import date

import pytest
from pydantic import ValidationError

from secure_query.auth import Principal, catalog_for_principal
from secure_query.kernel.catalog import Catalog
from secure_query.kernel.sql_validate import SqlValidationFailed, validate_sql
from secure_query.planner import MockLLMClient
from secure_query.planner.clarify import ambiguous_metrics, named_metrics
from secure_query.planner.sql_plan import plan_sql_question

TABLES = {
    "stock": "day datetime, shop int, item int, held int, ordered int, unit_cost float",
    "shops": "id int, city str",
    "items": "id int, kind str, price float, cost float",
    "cal": "day datetime, month int, quarter int, year int",
    "sales": "id int, day datetime, shop int, item int, qty int, returned int, amount float, cost float, ticket int",
}
KEYS = [
    "stock.day=cal.day", "stock.shop=shops.id", "stock.item=items.id",
    "sales.day=cal.day", "sales.shop=shops.id", "sales.item=items.id",
]  # fmt: skip
RETURNS = "SUM(returned) * 1.0 / NULLIF(SUM(qty), 0)"


def catalog(**rules) -> Catalog:
    return Catalog.model_validate(
        {
            "tenant_id": "t",
            "tables": [
                {
                    "name": name,
                    "columns": [dict(zip(("name", "dtype"), c.split())) for c in columns.split(", ")],
                    **({"snapshot": rules["snapshot"]} if name == "stock" and "snapshot" in rules else {}),
                }
                for name, columns in TABLES.items()
            ],
            "join_keys": [
                dict(zip(("left_table", "left_column", "right_table", "right_column"), key.replace("=", ".").split(".")))
                for key in KEYS
            ],
            **{k: v for k, v in rules.items() if k != "snapshot"},
        }
    )


LEVELS = catalog(snapshot={"date": "day", "per": ["shop", "item"], "levels": ["held", "ordered"]})
ENDS = catalog(data_ends="2009-12-31")
METRICS = catalog(
    metrics=[
        {"id": "return_rate", "kind": "formula", "description": "units returned per unit sold", "source": "sales",
         "formula": RETURNS, "terms": ["return rate", "rate of return"]},
        {"id": "margin", "kind": "formula", "description": "sales less their cost", "source": "sales",
         "formula": "SUM(amount) - SUM(cost)", "terms": ["gross margin"]},
        {"id": "margin_pct", "kind": "formula", "description": "margin over sales", "source": "sales",
         "formula": "(SUM(amount) - SUM(cost)) * 100.0 / NULLIF(SUM(amount), 0)",
         "terms": ["gross margin percentage", "gross margin %"]},
        {"id": "markup", "kind": "formula", "description": "price over cost", "source": "items",
         "formula": "price - cost", "terms": ["markup"]},
    ]
)  # fmt: skip


def codes(sql: str, rules: Catalog) -> set[str]:
    try:
        validate_sql(sql, rules)
    except SqlValidationFailed as exc:
        return {e.code for e in exc.errors}
    return set()


# Levels

ONE_DAY = {
    "a day named": "SELECT SUM(held) FROM stock WHERE day = DATE '2009-12-31'",
    "the last day": "SELECT SUM(held) FROM stock WHERE day = (SELECT MAX(day) FROM stock)",
    "each day": "SELECT day, SUM(held) FROM stock GROUP BY day",
    "each day, by city": """SELECT s.day, c.city, SUM(s.held) FROM stock s JOIN shops c ON c.id = s.shop
        GROUP BY s.day, c.city""",
    "the calendar's day": "SELECT k.day, SUM(s.held) FROM stock s JOIN cal k ON k.day = s.day GROUP BY k.day",
    "the last day of each quarter": """WITH e AS (SELECT year, quarter, MAX(day) AS day FROM cal GROUP BY year, quarter)
        SELECT e.year, e.quarter, SUM(s.held) FROM stock s JOIN e ON e.day = s.day GROUP BY e.year, e.quarter""",
    "the last day of each quarter that has stock": """WITH e AS (SELECT k.year, k.quarter, MAX(s.day) AS day FROM stock s
        JOIN cal k ON k.day = s.day GROUP BY k.year, k.quarter)
        SELECT e.year, e.quarter, c.city, SUM(s.held) FROM stock s JOIN e ON e.day = s.day JOIN shops c ON c.id = s.shop
        GROUP BY e.year, e.quarter, c.city""",
    "the last day of each month, cut from the day": """WITH e AS (SELECT DATE_TRUNC('month', day) AS month, MAX(day) AS day
        FROM stock GROUP BY 1) SELECT e.month, SUM(s.held) FROM stock s JOIN e ON e.day = s.day GROUP BY e.month""",
    "each product's own last day": """WITH l AS (SELECT shop, item, MAX(day) AS day FROM stock GROUP BY shop, item)
        SELECT SUM(s.held) FROM stock s JOIN l ON l.shop = s.shop AND l.item = s.item AND l.day = s.day""",
    "each product's last row, by ROW_NUMBER": """SELECT i.kind, SUM(s.held) FROM (SELECT item, held, ROW_NUMBER() OVER
        (PARTITION BY shop, item ORDER BY day DESC) AS n FROM stock) s JOIN items i ON i.id = s.item WHERE s.n = 1
        GROUP BY i.kind""",
    "each product's last row of each month": """SELECT month, SUM(held) FROM (SELECT k.month, k.year, s.held, ROW_NUMBER()
        OVER (PARTITION BY s.shop, s.item, k.year, k.month ORDER BY s.day DESC) AS n FROM stock s
        JOIN cal k ON k.day = s.day WHERE k.year = 2009) t WHERE n = 1 GROUP BY month""",
    "a day asked for by each row": """SELECT SUM(s.held) FROM stock s WHERE s.day = (SELECT MAX(x.day) FROM stock x
        WHERE x.shop = s.shop AND x.item = s.item)""",
    "the average of daily totals": """SELECT AVG(t.held) FROM (SELECT day, SUM(held) AS held FROM stock GROUP BY day) t""",
    "the total over the number of days": "SELECT SUM(held) * 1.0 / NULLIF(COUNT(DISTINCT day), 0) FROM stock",
    "the average level of each product, added up": """SELECT SUM(a.held) FROM (SELECT shop, item, AVG(held) AS held FROM stock
        GROUP BY shop, item) a""",
    "totals by day and city, added up for each day": """SELECT d.day, SUM(d.held) FROM (SELECT s.day, c.city, SUM(s.held) AS held
        FROM stock s JOIN shops c ON c.id = s.shop GROUP BY s.day, c.city) d GROUP BY d.day""",
    "one product in one shop": "SELECT day, SUM(held) FROM stock WHERE shop = 1 AND item = 2 GROUP BY day",
    "the value held on a day": """SELECT SUM(s.held * s.unit_cost) FROM stock s WHERE s.day = DATE '2009-12-31'""",
    "days without stock": "SELECT SUM(CASE WHEN held = 0 THEN 1 ELSE 0 END) FROM stock",
    "a share of each day's total": "SELECT day, shop, held / SUM(held) OVER (PARTITION BY day) FROM stock",
    "days without stock, another way": "SELECT SUM(CASE held WHEN 0 THEN 1 ELSE 0 END) FROM stock",
    "a level that only divides": "SELECT SUM(unit_cost / NULLIF(held, 0)) FROM stock",
    "a share of the day's total": """SELECT shop, SUM(held) / SUM(SUM(held)) OVER () FROM stock WHERE day = DATE '2009-12-31'
        GROUP BY shop""",
    "the highest level": "SELECT item, MAX(held) FROM stock GROUP BY item",
    "a column that is not a level": "SELECT SUM(unit_cost) FROM stock",
}

MANY_DAYS = {
    "every day": "SELECT SUM(held) FROM stock",
    "a year of days": "SELECT SUM(s.held) FROM stock s JOIN cal k ON k.day = s.day WHERE k.year = 2009",
    "each month": "SELECT k.month, SUM(s.held) FROM stock s JOIN cal k ON k.day = s.day GROUP BY k.month",
    "each month, cut from the day": "SELECT DATE_TRUNC('month', day), SUM(held) FROM stock GROUP BY 1",
    "every product": "SELECT item, SUM(held) FROM stock GROUP BY item",
    "a product in a shop": "SELECT SUM(held) FROM stock WHERE shop = 1 AND item = 2",
    "its value": "SELECT SUM(held * unit_cost) FROM stock",
    "through a subquery": "SELECT SUM(s.h) FROM (SELECT shop, held AS h FROM stock) s",
    "daily totals added up": "SELECT SUM(t.held) FROM (SELECT day, SUM(held) AS held FROM stock GROUP BY day) t",
    "month ends added up": """WITH e AS (SELECT year, month, MAX(day) AS day FROM cal GROUP BY year, month), m AS
        (SELECT e.year, e.month, SUM(s.held) AS held FROM stock s JOIN e ON e.day = s.day GROUP BY e.year, e.month)
        SELECT m.year, SUM(m.held) FROM m GROUP BY m.year""",
    "the highest of each month, added up": """SELECT SUM(m.held) FROM (SELECT DATE_TRUNC('month', day) AS month, shop, item,
        MAX(held) AS held FROM stock GROUP BY 1, 2, 3) m""",
    "a running total": "SELECT day, SUM(held) OVER (PARTITION BY shop, item ORDER BY day) FROM stock",
    "a window over a product": "SELECT day, held, SUM(held) OVER (PARTITION BY item) FROM stock",
    "daily totals with their total": """SELECT day, SUM(held) FROM stock GROUP BY ROLLUP (day)""",
    "over the number of shops": "SELECT SUM(held) / COUNT(DISTINCT shop) FROM stock",
    "both sides of a union": """SELECT SUM(u.held) FROM (SELECT day, held FROM stock WHERE shop = 1 UNION ALL
        SELECT day, held FROM stock WHERE shop = 2) u""",
    "a condition that picks a year": "SELECT SUM(CASE WHEN YEAR(day) = 2009 THEN held ELSE 0 END) FROM stock",
}


@pytest.mark.parametrize("name", ONE_DAY)
def test_a_level_is_totalled_on_one_day(name: str) -> None:
    assert codes(ONE_DAY[name], LEVELS) == set()


@pytest.mark.parametrize("name", MANY_DAYS)
def test_a_level_is_never_added_up_across_days(name: str) -> None:
    assert "sql.level" in codes(MANY_DAYS[name], LEVELS)
    assert "sql.level" not in codes(MANY_DAYS[name], catalog())  # only where the owner says so


def test_a_stock_row_is_one_for_its_day_and_product() -> None:
    """Declaring the levels also says what a row is: joined on all of it, a sale meets one row."""
    sql = "SELECT SUM(x.amount) FROM sales x JOIN stock s ON s.day = x.day AND s.shop = x.shop"
    assert codes(f"{sql} AND s.item = x.item", LEVELS) == set()
    assert codes(sql, LEVELS) == {"sql.fan_out"}  # a shop's stock has a row for each product
    assert codes(f"{sql} AND s.item = x.item", catalog()) == {"sql.fan_out"}


# The end of the data


@pytest.mark.parametrize(
    "condition",
    ["day > CURRENT_DATE - INTERVAL 30 DAY", "YEAR(day) = YEAR(NOW()) - 1", "day = TODAY()", "day < CURRENT_TIMESTAMP",
     "day = CAST('today' AS DATE)"],
)  # fmt: skip
def test_no_query_reads_the_clock_where_the_data_ends(condition: str) -> None:
    sql = f"SELECT COUNT(*) FROM sales WHERE {condition}"
    assert codes(sql, ENDS) & {"sql.clock", "sql.function"}  # DuckDB's NOW() is not on the function list
    assert "sql.clock" not in codes(sql, catalog())
    assert codes("SELECT COUNT(*) FROM sales WHERE day > DATE '2009-12-31' - INTERVAL 30 DAY", ENDS) == set()


# Metrics


def compiled(sql: str) -> str:
    return validate_sql(sql, METRICS).compiled.sql


def test_a_metric_is_the_owners_formula() -> None:
    sql = compiled("SELECT c.city, METRIC(return_rate) FROM sales s JOIN shops c ON c.id = s.shop GROUP BY c.city")
    assert 'SUM("s"."returned") * 1.0 / NULLIF(SUM("s"."qty"), 0) AS "return_rate"' in sql
    assert compiled("SELECT METRIC('return_rate') AS r FROM sales") == compiled('SELECT METRIC("return_rate") AS r FROM sales')


def test_a_metric_works_wherever_a_total_does() -> None:
    sql = compiled(
        "SELECT shop, 2 * METRIC(margin) AS m FROM sales GROUP BY shop HAVING METRIC(margin) > 5 ORDER BY METRIC(return_rate)"
    )
    assert '2 * (SUM("sales"."amount") - SUM("sales"."cost"))' in sql and "METRIC" not in sql
    ranked = "SELECT shop, RANK() OVER (ORDER BY METRIC(margin) DESC) AS place FROM sales GROUP BY shop"
    assert "METRIC" not in compiled(ranked)
    assert "METRIC" not in compiled("SELECT id FROM items WHERE METRIC(markup) > 3")  # over single rows


def test_a_metric_over_some_of_the_rows() -> None:
    """2008 beside 2009: every total of the formula takes the FILTER, and the OVER."""
    sql = compiled(
        "SELECT shop, METRIC(return_rate) FILTER (WHERE item = 8) AS a, METRIC(return_rate) FILTER (WHERE item = 9) AS b "
        "FROM sales GROUP BY shop"
    )
    for item in (8, 9):
        only = f'FILTER(WHERE "sales"."item" = {item})'
        assert f'SUM("sales"."returned") {only} * 1.0 / NULLIF(SUM("sales"."qty") {only}, 0)' in sql
    sql = compiled("SELECT day, METRIC(margin) OVER (PARTITION BY shop) AS m FROM sales")
    assert sql.count('OVER (PARTITION BY "sales"."shop")') == 2
    assert "sql.level" not in codes("SELECT METRIC(margin) FILTER (WHERE shop = 1) FROM sales", METRICS)


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        ("SELECT METRIC(profit) FROM sales", "there is no METRIC(profit)"),
        ("SELECT METRIC(return_rate) FROM shops", "needs sales once"),
        ("SELECT METRIC(return_rate) FROM sales a JOIN sales b ON a.item = b.item", "needs sales once"),
        ("SELECT AVG(METRIC(return_rate)) FROM sales", "a total already"),
        ("SELECT shop FROM sales WHERE METRIC(return_rate) > 1 GROUP BY shop", "in HAVING"),
        ("SELECT SUM(CASE WHEN shop = 1 THEN METRIC(margin) END) FROM sales", "give it FILTER (WHERE ...)"),
        ("SELECT METRIC(markup) FILTER (WHERE id = 1) FROM items", "a value of each row"),
        ("SELECT shop FROM sales UNION ALL SELECT id FROM shops ORDER BY METRIC(margin)", "needs sales once"),
    ],
)
def test_a_misused_metric_says_what_to_do(sql: str, why: str) -> None:
    with pytest.raises(SqlValidationFailed) as info:
        validate_sql(sql, METRICS)
    assert why in str(info.value)


def test_a_metric_keeps_the_other_checks() -> None:
    joined = "SELECT METRIC(margin) FROM sales s JOIN stock k ON k.item = s.item WHERE k.held > 0"
    assert "sql.fan_out" in codes(joined, METRICS)


@pytest.mark.parametrize("formula", ["SUM(nothing)", "SUM(sales.qty", "SUM(qty) OVER (ORDER BY nothing)", "pg_sleep(9)"])
def test_a_formula_is_checked_when_the_catalog_is_loaded(formula: str) -> None:
    metric = {"id": "m", "kind": "formula", "description": "", "source": "sales", "formula": formula}
    with pytest.raises(ValidationError):
        catalog(metrics=[metric])


@pytest.mark.parametrize("name", ["ReturnRate", "return-rate", "2008_rate"])
def test_a_formulas_id_is_one_the_model_can_write(name: str) -> None:
    with pytest.raises(ValidationError):
        catalog(metrics=[{"id": name, "kind": "formula", "description": "", "source": "sales", "formula": "SUM(qty)"}])


def test_a_question_that_names_a_metric() -> None:
    assert named_metrics("What was the return rate by city?", METRICS) == {"return rate": ["return_rate"]}
    assert named_metrics("Return rates of each shop", METRICS) == {"return rate": ["return_rate"]}
    # The longer name is not also the shorter one.
    assert named_metrics("Which shop has the best gross margin %?", METRICS) == {"gross margin %": ["margin_pct"]}
    assert named_metrics("Gross margin and gross margin percentage", METRICS) == {
        "gross margin": ["margin"], "gross margin percentage": ["margin_pct"],
    }  # fmt: skip
    assert named_metrics("How many shops are there?", METRICS) == {}
    assert ambiguous_metrics("margin and return rate", METRICS) is None


def test_the_one_repair_is_told_everything() -> None:
    """The metric the question names, the clock and the repeated rows, in one message."""
    rules = METRICS.model_copy(update={"data_ends": date(2009, 12, 31)})
    first = """SELECT SUM(s.amount) - SUM(s.cost) AS m FROM sales s JOIN stock k ON k.item = s.item
        WHERE s.day > CURRENT_DATE - INTERVAL 30 DAY"""
    good = "SELECT METRIC(margin) AS m FROM sales WHERE day > DATE '2009-12-31' - INTERVAL 30 DAY"
    client = MockLLMClient([json.dumps({"sql": sql}) for sql in (first, good)])
    result = plan_sql_question("What was the gross margin of the last 30 days?", rules, client)
    assert result.status == "ok" and result.attempts == 2 and "METRIC" not in result.compiled.sql
    told = client.calls[-1][-1]["content"]
    assert all(code in told for code in ("write METRIC(margin)", "sql.clock", "sql.fan_out"))
    # Twice without the metric is a refusal, not the model's own formula.
    own = json.dumps({"sql": "SELECT SUM(amount) - SUM(cost) AS m FROM sales"})
    refused = plan_sql_question("What was the gross margin?", rules, MockLLMClient([own, own]))
    assert refused.clarify_code == "validation_failed"


def test_the_rules_hold_in_a_persons_slice_of_the_catalog() -> None:
    """A table the person may not read takes its metrics with it; nothing else changes."""
    spec = METRICS.model_dump() | {"tables": LEVELS.model_dump()["tables"], "data_ends": date(2009, 12, 31)}
    whole = Catalog.model_validate(spec)
    person = Principal(principal_id="p", tenant_id="t", allowed_tables=frozenset({"stock", "cal", "items"}))
    seen = catalog_for_principal(whole, person)
    assert "sql.level" in codes(MANY_DAYS["each month"], seen)
    assert "sql.clock" in codes("SELECT COUNT(*) FROM stock WHERE day < CURRENT_DATE", seen)
    assert [m.id for m in seen.metrics] == ["markup"]
    assert named_metrics("the return rate and the markup", seen) == {"markup": ["markup"]}


def test_the_prompt_says_only_what_is_declared() -> None:
    plain = catalog().planner_summary()
    assert "level" not in plain and "metrics" not in plain and "data ends" not in plain
    assert "stock.held, ordered: one row per shop, item for each day" in LEVELS.planner_summary()
    assert "the data ends on 2009-12-31" in ENDS.planner_summary()
    assert f"METRIC(return_rate) over sales: units returned per unit sold, also called return rate, rate of return = {RETURNS}" in (
        METRICS.planner_summary()
    )


@pytest.mark.parametrize(
    "snapshot", [{"date": "nope", "per": ["shop"], "levels": ["held"]}, {"date": "day", "per": [], "levels": ["held"]}]
)
def test_a_snapshot_names_real_columns(snapshot: dict) -> None:
    with pytest.raises(ValidationError):
        catalog(snapshot=snapshot)
