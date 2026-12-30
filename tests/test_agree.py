"""One row per airport and year (`key`), a question's years (`period`), and two forms of one answer (planner/agree.py)."""

from __future__ import annotations

import json

import duckdb
import pytest
from pydantic import ValidationError

from secure_query.kernel.catalog import Catalog, CertifiedQuery
from secure_query.kernel.errors import SourceUnavailable
from secure_query.kernel.rules import period_errors
from secure_query.kernel.sql_validate import SqlValidationFailed, validate_sql
from secure_query.planner import MockLLMClient
from secure_query.planner.sql_plan import plan_sql_question

TABLES = {
    "ports": "code str, name str, state str, big int",
    "states": "id str, title str",
    "boarded": "port str, yr int, pax int",
    "landed": "port str, yr int, ops int",
    "lists": "id int, label str",
    "member": "port str, list int",
}
KEYS = ["boarded.port=ports.code", "landed.port=ports.code", "member.port=ports.code", "member.list=lists.id", "ports.state=states.id"]


def catalog(**declared: dict) -> Catalog:
    tables = [
        {"name": n, "columns": [dict(zip(("name", "dtype"), c.split())) for c in cols.split(", ")], **declared.get(n, {})}
        for n, cols in TABLES.items()
    ]
    names = ("left_table", "left_column", "right_table", "right_column")
    return Catalog.model_validate(
        {"tenant_id": "t", "tables": tables, "join_keys": [dict(zip(names, k.replace("=", ".").split("."))) for k in KEYS]}
    )


YEARS = {"key": ["port", "yr"], "period": "yr"}
PLAIN = catalog()
OWNED = catalog(boarded=YEARS, landed=YEARS, member={"key": ["port", "list"]}, lists={"key": ["label"]})


@pytest.fixture
def db():
    con = duckdb.connect()
    con.execute("""CREATE TABLE ports AS SELECT * FROM (VALUES ('AA', 'Alba', 'TX', 1), ('BB', 'Bray', 'TX', 1), ('CC', 'Cove', 'OK', 0),
        ('DD', 'Twin', 'OK', 0), ('EE', 'Twin', 'OK', 0)) t(code, name, state, big);
        CREATE TABLE states AS SELECT * FROM (VALUES ('TX', 'Texas'), ('OK', 'Oklahoma')) t(id, title);
        CREATE TABLE boarded AS SELECT code AS port, yr, (ascii(code) * 7 + yr % 10) * 11 AS pax FROM ports, (VALUES (2023), (2024)) y(yr);
        CREATE TABLE landed AS SELECT code AS port, yr, ascii(code) + yr % 10 * 3 AS ops FROM ports, (VALUES (2023), (2024)) y(yr);
        CREATE TABLE lists AS SELECT * FROM (VALUES (1, 'core'), (2, 'wide')) t(id, label);
        CREATE TABLE member AS SELECT code AS port, id AS list FROM ports, lists WHERE id = 2 OR big = 1""")
    return con


def codes(sql: str, rules: Catalog) -> set[str]:
    try:
        validate_sql(sql, rules)
    except SqlValidationFailed as exc:
        return {e.code for e in exc.errors}
    return set()


RATIO = "SELECT o.port, SUM(o.ops) * 1.0 / SUM(b.pax) AS r FROM landed o JOIN boarded b ON b.port = o.port"


def test_a_key_of_two_columns_shows_which_joins_repeat_no_rows(db) -> None:
    one_year = f"{RATIO} WHERE o.yr = 2024 AND b.yr = 2024 GROUP BY o.port"
    assert codes(one_year, PLAIN) == {"sql.fan_out"} and codes(one_year, OWNED) == set()
    alone = "SELECT (SELECT SUM(ops) FROM landed WHERE yr = 2024 AND port = 'AA') * 1.0 / (SELECT SUM(pax) FROM boarded WHERE yr = 2024 AND port = 'AA')"
    assert db.execute(one_year + " HAVING o.port = 'AA'").fetchone()[1] == db.execute(alone).fetchone()[0]
    assert codes(f"{RATIO} AND b.yr = o.yr GROUP BY o.port", OWNED) == set()  # each year beside itself
    named = "SELECT SUM(b.pax) FROM boarded b JOIN member m ON m.port = b.port JOIN lists l ON l.id = m.list WHERE b.yr = 2024 AND l.label = 'core'"
    assert codes(named, OWNED) == set()


@pytest.mark.parametrize(
    "sql",
    [
        f"{RATIO} WHERE o.yr = 2024 GROUP BY o.port",  # every year of one beside one year of the other
        f"{RATIO} WHERE o.yr IN (2023, 2024) AND b.yr IN (2023, 2024) GROUP BY o.port",
        f"{RATIO} WHERE o.yr >= 2024 AND b.yr >= 2024 GROUP BY o.port",
        "SELECT SUM(b.pax) FROM boarded b JOIN landed o ON o.yr = b.yr",  # the year alone joins every port to every other
        "SELECT SUM(b.pax) FROM boarded b JOIN member m ON m.port = b.port WHERE b.yr = 2024",  # a port on two lists
    ],
)
def test_a_total_over_repeated_rows_stays_refused(sql: str) -> None:
    assert codes(sql, OWNED) & {"sql.fan_out", "sql.join", "sql.join_not_allowed"}


@pytest.mark.parametrize(
    ("sql", "said"),
    [
        ("SELECT SUM(pax) FROM boarded", False),
        ("SELECT port FROM boarded ORDER BY pax DESC LIMIT 1", False),
        ("SELECT b.port FROM boarded b JOIN landed o ON o.port = b.port WHERE b.yr = 2024", False),
        ("WITH t AS (SELECT port, SUM(pax) AS p FROM boarded GROUP BY port) SELECT * FROM t", False),
        ("SELECT SUM(pax) FROM boarded WHERE yr = 2024", True),
        ("SELECT yr, SUM(pax) FROM boarded GROUP BY yr", True),
        ("SELECT SUM(pax) FILTER (WHERE yr = 2024) - SUM(pax) FILTER (WHERE yr = 2023) FROM boarded", True),
        ("SELECT SUM(pax) FROM boarded WHERE yr BETWEEN 2023 AND 2024", True),
        ("SELECT COUNT(*) FROM ports", True),
    ],
)
def test_a_query_says_which_periods_it_means(sql: str, said: bool) -> None:
    assert (period_errors(sql, OWNED) == []) is said
    assert period_errors(sql, PLAIN) == []
    assert "sql.period" not in codes(sql, OWNED)  # a rule about the question: a value lookup may read every period


def ask(db, first: str, *second: str, rules: Catalog = OWNED):
    run = lambda q: db.cursor().execute(q.sql).fetchall()  # noqa: E731 — the two readings run at the same time
    reply = lambda *s: MockLLMClient([json.dumps({"sql": x}) for x in s])  # noqa: E731
    return plan_sql_question("q", rules, reply(first), value_probe=run, answer_probe=run, check_client=reply(*second))


def test_a_left_out_year_goes_back_to_the_model(db) -> None:
    all_years, one_year = "SELECT SUM(pax) FROM boarded", "SELECT SUM(pax) FROM boarded WHERE yr = 2024"
    mended = ask(db, one_year, all_years, one_year)  # the second reader leaves it out, is told, and agrees
    assert mended.status == "ok"
    assert ask(db, all_years, one_year).status == "clarify"


def test_a_database_that_is_down_is_not_the_questions_fault() -> None:
    def down(_query):
        raise SourceUnavailable("down")

    reply = lambda text: MockLLMClient([text])  # noqa: E731
    sql, refusal = json.dumps({"sql": "SELECT code FROM ports"}), json.dumps({"cannot_answer": True, "reason": "no such data"})
    probes = {"value_probe": down, "answer_probe": down}
    with pytest.raises(SourceUnavailable):
        plan_sql_question("q", OWNED, reply(sql), check_client=reply(sql), **probes)
    refused = plan_sql_question("q", OWNED, reply(refusal), check_client=reply(sql), **probes)
    assert refused.clarify_code == "planner_refusal"  # known without the database


TOP = "SELECT port FROM boarded WHERE yr = 2024 ORDER BY pax DESC LIMIT 1"
SHARE = "SUM(CASE WHEN big = 1 THEN 1 ELSE 0 END) * {} / COUNT(*) AS s FROM ports WHERE code <> 'EE' AND code <> 'BB'"
SAME = {
    "a code or its name": ("SELECT code FROM ports WHERE big = 1", "SELECT name FROM ports WHERE big = 1"),
    "one code or its name": (TOP.replace("DESC", ""), "SELECT p.name FROM boarded b JOIN ports p ON p.code = b.port WHERE b.yr = 2024 ORDER BY b.pax LIMIT 1"),
    "by a state's code or its name": (
        "SELECT p.state, SUM(b.pax) AS n FROM boarded b JOIN ports p ON p.code = b.port WHERE b.yr = 2024 GROUP BY p.state",
        "SELECT s.title, SUM(b.pax) AS n FROM boarded b JOIN ports p ON p.code = b.port JOIN states s ON s.id = p.state WHERE b.yr = 2024 GROUP BY s.title",
    ),
    "a share or per cent": (f"SELECT {SHARE.format('1.0')}", f"SELECT {SHARE.format('100.0')}"),
    "the first or the ranked list": (TOP, "SELECT port, pax FROM boarded WHERE yr = 2024 ORDER BY pax DESC"),
    "one row or two": (
        "SELECT (SELECT SUM(pax) FROM boarded WHERE yr = 2023) AS a, (SELECT SUM(pax) FROM boarded WHERE yr = 2024) AS b",
        "SELECT SUM(pax) AS n FROM boarded WHERE yr = 2023 UNION ALL SELECT SUM(pax) FROM boarded WHERE yr = 2024",
    ),
}  # fmt: skip
OTHER = {
    "another port's name": ("SELECT code FROM ports WHERE code = 'AA'", "SELECT name FROM ports WHERE code = 'BB'"),
    "a name two ports share": ("SELECT code FROM ports WHERE code = 'DD'", "SELECT name FROM ports WHERE code = 'DD'"),
    "the first by something else": (TOP, "SELECT port, pax FROM boarded WHERE yr = 2024 ORDER BY pax"),
    "the first of another year": (TOP, "SELECT port, pax FROM boarded WHERE yr = 2023 ORDER BY pax DESC"),
    "a list in no order": (TOP, "SELECT port, pax FROM boarded WHERE yr = 2024 ORDER BY port"),
    "the first, by a measure with other numbers": (TOP, "SELECT o.port, o.ops FROM landed o WHERE o.yr = 2024 ORDER BY o.ops DESC"),
    "a hundred times, by chance": ("SELECT 1 AS n FROM lists WHERE id = 1", "SELECT 100 AS n FROM lists WHERE id = 1"),
    "one number of two is another": (
        "SELECT (SELECT SUM(pax) FROM boarded WHERE yr = 2023) AS a, (SELECT SUM(ops) FROM landed WHERE yr = 2024) AS b",
        "SELECT SUM(pax) AS n FROM boarded WHERE yr = 2023 UNION ALL SELECT SUM(pax) FROM boarded WHERE yr = 2024",
    ),
}  # fmt: skip


@pytest.mark.parametrize("name", SAME)
def test_two_forms_of_one_answer_agree(db, name: str) -> None:
    for one, other in (SAME[name], SAME[name][::-1]):
        assert ask(db, one, other).status == "ok"


@pytest.mark.parametrize("name", OTHER)
def test_two_answers_stay_two_answers(db, name: str) -> None:
    for one, other in (OTHER[name], OTHER[name][::-1]):
        assert ask(db, one, other).clarify_code == "unstable_answer"


def test_the_fuller_form_is_the_one_shown(db) -> None:
    ranked = SAME["the first or the ranked list"]
    assert ask(db, *ranked).from_second_reading and not ask(db, *ranked[::-1]).from_second_reading
    named = SAME["one row or two"]
    assert not ask(db, *named).from_second_reading and ask(db, *named[::-1]).from_second_reading


def test_a_key_and_a_period_are_real_columns_and_the_prompt_names_them() -> None:
    for wrong in ({"key": ["nope"]}, {"period": "nope"}):
        with pytest.raises(ValidationError):
            catalog(boarded=wrong)
    said = OWNED.planner_summary()
    assert "boarded: one row for each port and yr" in said and "  - landed: yr" in said
    assert "one row for each" not in PLAIN.planner_summary() and "periods" not in PLAIN.planner_summary()


def _pair(first: str, second: str, one: int, other: int) -> str:
    pax = "MAX(CASE WHEN yr = {} THEN pax END) AS {}"
    return f"SELECT port, {pax.format(one, first)}, {pax.format(other, second)} FROM boarded GROUP BY port"


CROSSED = {
    "each name over the other's numbers": (_pair("before", "after", 2023, 2024), _pair("before", "after", 2024, 2023)),
    "one name kept, over the other's numbers": (_pair("before", "after", 2023, 2024), _pair("after", "later", 2023, 2024)),
    "other names in another order": (_pair("before", "after", 2023, 2024), _pair("later", "earlier", 2024, 2023)),
    "in one row": (
        "SELECT SUM(CASE WHEN yr = 2023 THEN pax END) AS a, SUM(CASE WHEN yr = 2024 THEN pax END) AS b FROM boarded",
        "SELECT SUM(CASE WHEN yr = 2024 THEN pax END) AS a, SUM(CASE WHEN yr = 2023 THEN pax END) AS b FROM boarded",
    ),
    "with one more column": (
        _pair("before", "after", 2023, 2024),
        _pair("before", "after", 2024, 2023).replace("SELECT port", "SELECT port, COUNT(*) AS n"),
    ),
    "small rates": ("SELECT port, 0.00001 AS r FROM boarded WHERE yr = 2024", "SELECT port, 0.00004 AS r FROM boarded WHERE yr = 2024"),
}


@pytest.mark.parametrize("name", CROSSED)
def test_numbers_under_each_others_names_are_two_answers(db, name: str) -> None:
    for one, other in (CROSSED[name], CROSSED[name][::-1]):
        assert ask(db, one, other, rules=PLAIN).clarify_code == "unstable_answer"


def test_the_order_of_named_columns_does_not_matter(db) -> None:
    turned = "SELECT MAX(CASE WHEN yr = 2024 THEN pax END) AS after, port, MAX(CASE WHEN yr = 2023 THEN pax END) AS before FROM boarded GROUP BY port"
    assert ask(db, _pair("before", "after", 2023, 2024), turned, rules=PLAIN).status == "ok"
    assert ask(db, _pair("before", "after", 2023, 2024), _pair("y2023", "y2024", 2023, 2024), rules=PLAIN).status == "ok"


def test_an_approved_query_may_list_its_columns_in_another_order(db) -> None:
    approved = "SELECT port, pax, ops FROM (SELECT b.port, b.pax, o.ops FROM boarded b JOIN landed o ON o.port = b.port AND o.yr = b.yr WHERE b.yr = 2024)"
    rules = OWNED.model_copy(update={"certified": [CertifiedQuery(id="c1", question="pax and ops by port", sql=approved)]})
    run = lambda q: db.cursor().execute(q.sql).fetchall()  # noqa: E731
    routed, turned = json.dumps({"certified": "c1"}), json.dumps({"sql": approved.replace("port, pax, ops", "port, ops, pax", 1)})
    checks = MockLLMClient([routed, turned])
    planned = plan_sql_question("q", rules, MockLLMClient([routed]), value_probe=run, answer_probe=run, check_client=checks)
    assert planned.status == "ok" and planned.certified_id == "c1"
