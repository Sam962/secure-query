"""Certified answers: analyst-approved question/SQL pairs the planner may route to."""

from __future__ import annotations

import json

import pytest

from secure_query.demo.chinook import sample_catalog
from secure_query.kernel.catalog import CertifiedQuery
from secure_query.planner.sql_plan import build_sql_prompt, plan_sql_question

APPROVED = 'SELECT "Country", COUNT(*) AS customers FROM "Customer" GROUP BY "Country"'
CATALOG = sample_catalog().model_copy(
    update={"certified": [CertifiedQuery(id="customers_by_country", question="How many customers per country?",
                                         sql=APPROVED)]}
)


class Replies:
    def __init__(self, *replies: dict) -> None:
        self.replies = [json.dumps(r) for r in replies]
        self.sent: list[str] = []

    def complete(self, messages, response_format=None) -> str:
        self.sent.append(messages[-1]["content"])
        return self.replies.pop(0)


def test_prompt_lists_certified_answers_only_when_there_are_some() -> None:
    assert "customers_by_country: How many customers per country?" in build_sql_prompt("q", CATALOG)
    assert '{"certified": "<id>"}' in build_sql_prompt("q", CATALOG)
    assert "certified" not in build_sql_prompt("q", sample_catalog())


def test_prompt_shows_each_certified_answers_sql_on_one_line() -> None:
    multiline = sample_catalog().model_copy(update={"certified": [CertifiedQuery(
        id="by_country", question="Customers per country?",
        sql='SELECT "Country", COUNT(*)\n  FROM "Customer"\n GROUP BY "Country"')]})
    prompt = build_sql_prompt("q", multiline)
    assert '  - by_country: Customers per country?\n    sql: SELECT "Country", COUNT(*) FROM "Customer" GROUP BY "Country"\n' in prompt


def test_a_routed_question_runs_the_approved_sql() -> None:
    result = plan_sql_question("Count customers in each country", CATALOG, Replies({"certified": "customers_by_country"}))
    assert result.status == "ok" and result.certified_id == "customers_by_country"
    assert result.source_sql == APPROVED
    assert '"Country"' in result.compiled.sql and "COUNT(*)" in result.compiled.sql


def test_an_unknown_id_is_sent_back_for_repair() -> None:
    client = Replies({"certified": "nope"}, {"sql": 'SELECT COUNT(*) AS n FROM "Customer"'})
    result = plan_sql_question("How many customers?", CATALOG, client)
    assert result.status == "ok" and result.certified_id is None
    assert "no certified answer has id 'nope'" in client.sent[-1]


def test_certified_sql_still_goes_through_the_kernel() -> None:
    leaky = sample_catalog().model_copy(
        update={"certified": [CertifiedQuery(id="emails", question="Customer emails?", sql='SELECT "Email" FROM "Customer"')]}
    )
    result = plan_sql_question("Customer emails?", leaky, Replies({"certified": "emails"}, {"certified": "emails"}),
                               max_repairs=1)
    assert result.status == "clarify" and result.compiled is None


def test_certified_ids_are_unique() -> None:
    with pytest.raises(ValueError, match="unique"):
        sample_catalog().model_copy(update={"certified": [CERT, CERT]}).model_validate(
            sample_catalog().model_copy(update={"certified": [CERT, CERT]}).model_dump()
        )


CERT = CertifiedQuery(id="a", question="q", sql="SELECT 1")


def test_a_person_sees_only_certified_answers_over_tables_they_may_read() -> None:
    from secure_query.auth import Principal, catalog_for_principal

    both = CATALOG.model_copy(update={"certified": [
        *CATALOG.certified,
        CertifiedQuery(id="invoices", question="How many invoices?", sql='SELECT COUNT(*) FROM "Invoice"'),
        CertifiedQuery(id="hidden", question="Total billed?",
                       sql='WITH "Invoice" AS (SELECT "Total" AS t FROM "Invoice") SELECT SUM(t) FROM "Invoice"'),
    ]})
    scoped = catalog_for_principal(both, Principal(principal_id="p", tenant_id=both.tenant_id,
                                                   allowed_tables=frozenset({"Customer"})))
    assert [c.id for c in scoped.certified] == ["customers_by_country"]


def test_the_answer_says_it_is_certified() -> None:
    from secure_query.api.service import ask
    from secure_query.auth import Principal
    from secure_query.engine.runtime import runtime_config

    outcome = ask("Count customers in each country", principal=Principal(principal_id="p", tenant_id=CATALOG.tenant_id),
                  config=runtime_config(), catalog=CATALOG, client=Replies({"certified": "customers_by_country"}),
                  review_only=True)
    assert outcome.status == "confirm"
    assert outcome.explanation == "Certified answer customers_by_country: How many customers per country?"


def _gate(first: dict, second: Replies):
    """Plan with the two-readings gate on: a probe answers per query, by the column grouped on."""
    def probe(query):
        return [("Paris", 2)] if '"City"' in query.sql or "City" in query.sql else [("USA", 13), ("Canada", 8)]

    return plan_sql_question("Count customers in each country", CATALOG, Replies(first), value_probe=probe,
                             check_client=second)


def test_a_route_both_readings_take_is_confirmed_by_a_reading_that_cannot_route() -> None:
    second = Replies({"certified": "customers_by_country"},
                     {"sql": 'SELECT "Country", COUNT(*) AS n FROM "Customer" GROUP BY "Country"'})
    result = _gate({"certified": "customers_by_country"}, second)
    assert result.status == "ok" and result.certified_id == "customers_by_country"
    confirm = second.sent[-1]
    assert "approved query for a similar question (How many customers per country?)" in confirm
    assert APPROVED in confirm and '{"certified": "<id>"}' not in confirm and "certified_answers" not in confirm


def test_a_route_the_confirming_reading_answers_differently_is_refused() -> None:
    second = Replies({"certified": "customers_by_country"},
                     {"sql": 'SELECT "City", COUNT(*) AS n FROM "Customer" GROUP BY "City"'})
    result = _gate({"certified": "customers_by_country"}, second)
    assert result.status == "clarify" and result.clarify_code == "unstable_answer"
    assert result.blocked is not None and '"City"' in result.second_blocked.sql


def test_a_route_against_a_free_reading_needs_no_third_reading() -> None:
    second = Replies({"sql": 'SELECT "Country", COUNT(*) AS n FROM "Customer" GROUP BY "Country"'})
    result = _gate({"certified": "customers_by_country"}, second)
    assert result.status == "ok" and result.certified_id == "customers_by_country"
    assert len(second.sent) == 1


@pytest.mark.parametrize(
    ("confirm_sql", "status"),
    [
        ('SELECT DISTINCT "Country" FROM "Customer"', "ok"),  # the approved answer's countries
        ('SELECT DISTINCT "City" FROM "Customer"', "clarify"),  # other values
    ],
)
def test_a_narrower_confirming_reading_is_checked_against_the_approved_answers_leading_columns(
    confirm_sql: str, status: str
) -> None:
    def probe(query):
        if "COUNT" in query.sql:  # the approved query: countries and their counts
            return [("USA", 13), ("Canada", 8)]
        return [("Paris",)] if "City" in query.sql else [("USA",), ("Canada",)]

    second = Replies({"certified": "customers_by_country"}, {"sql": confirm_sql})
    result = plan_sql_question("Which countries do customers live in?", CATALOG,
                               Replies({"certified": "customers_by_country"}), value_probe=probe, check_client=second)
    assert result.status == status


def test_the_approved_query_is_served_when_the_confirming_reading_shows_more() -> None:
    def probe(query):
        rows = [("USA", 13, "x"), ("Canada", 8, "y")]
        return rows if "MAX" in query.sql else [row[:2] for row in rows]

    second = Replies({"certified": "customers_by_country"},
                     {"sql": 'SELECT "Country", COUNT(*) AS n, MAX("City") AS c FROM "Customer" GROUP BY "Country"'})
    result = plan_sql_question("Count customers in each country", CATALOG, Replies({"certified": "customers_by_country"}),
                               value_probe=probe, check_client=second)
    assert result.status == "ok" and result.certified_id == "customers_by_country"
    assert not result.from_second_reading and "MAX" not in result.compiled.sql


def test_rows_compared_as_a_set_may_hold_values_that_are_not_hashable() -> None:
    from secure_query.planner.sql_plan import _probe_fingerprint

    def probe(query):
        return [(["a", "b"], 1), (["a", "b"], 2)] if query == "twice" else [(["a", "b"], 3)]

    assert _probe_fingerprint(probe, "twice", 1, True) == _probe_fingerprint(probe, "once", 1, True)
    assert _probe_fingerprint(probe, "twice", 1) != _probe_fingerprint(probe, "once", 1)
