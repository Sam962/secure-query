"""Ask pipeline: confirm gate, SQL rejection, production auth."""

from __future__ import annotations

import pytest

from secure_query.api.service import ask, production_auth_blocked
from secure_query.auth import Principal
from secure_query.demo.chinook import sample_catalog
from secure_query.engine.runtime import runtime_config
from secure_query.planner import MockLLMClient
from tests.conftest import requires_chinook


def test_review_only_does_not_need_the_database() -> None:
    outcome = ask(
        "revenue by country",
        principal=Principal(principal_id="demo-user", tenant_id="chinook"),
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient(),
        review_only=True,
    )
    assert outcome.status == "confirm"
    assert outcome.sql
    assert "SUM" in outcome.sql.upper()
    assert outcome.rows == []


def test_empty_question_is_invalid() -> None:
    outcome = ask(
        "  ",
        principal=Principal(principal_id="demo-user", tenant_id="chinook"),
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient(),
        review_only=True,
    )
    assert outcome.status == "clarify"
    assert outcome.clarify_code == "invalid_request"
    assert outcome.suggestions


def test_production_blocks_dev_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECURE_QUERY_ENV", "production")
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "dev")
    assert production_auth_blocked() is not None
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "token")
    assert production_auth_blocked() is None


def test_sql_planner_mode_applies_row_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from secure_query.kernel.logical_plan import ColumnRef, Eq, LiteralValue
    from secure_query.planner import MockLLMClient

    usa_only = Eq(
        op="eq",
        column=ColumnRef(table_id="Customer", column_id="Country"),
        value=LiteralValue(type="string", value="USA"),
    )
    outcome = ask(
        "How many invoices are there?",
        principal=Principal(principal_id="us-team", tenant_id="chinook", row_filters=(usa_only,)),
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) FROM Invoice"})]),
        review_only=True,
    )
    assert outcome.status == "confirm"
    assert "EXISTS" in outcome.sql and "'USA'" in outcome.sql


@requires_chinook
def test_reviewed_sql_gets_row_filters_from_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review carries the model's SQL before row filters; execute re-applies them,
    so a client cannot drop the principal's filter and keep the hash."""
    import json

    from secure_query.api.service import execute_reviewed
    from secure_query.kernel.logical_plan import ColumnRef, Eq, LiteralValue

    usa_only = Eq(
        column=ColumnRef(table_id="Invoice", column_id="BillingCountry"),
        value=LiteralValue(type="string", value="USA"),
    )
    principal = Principal(principal_id="us-team", tenant_id="chinook", row_filters=(usa_only,))
    reviewed = ask(
        "How many invoices are there?",
        principal=principal,
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Invoice"})]),
        review_only=True,
    )
    assert reviewed.status == "confirm", reviewed.clarify_message
    assert "USA" not in reviewed.review["sql"]  # the model's SQL, before the filter
    assert "'USA'" in reviewed.sql
    ran = execute_reviewed(
        "How many invoices are there?", principal=principal, config=runtime_config(),
        catalog=sample_catalog(), **{k: v for k, v in reviewed.review.items() if k != "signature"},
        signature=reviewed.review["signature"],
    )
    assert ran.status == "ok" and ran.audit["plan_hash"] == reviewed.review["plan_hash"]
    assert "'USA'" in ran.sql


@requires_chinook
def test_ask_runs_the_consistency_gate_with_the_clients_own_second_reader(monkeypatch) -> None:
    """Regression: API and CLI pass their client in, and that used to switch the gate off."""
    import json

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    config = runtime_config()
    alice = Principal(principal_id="alice", tenant_id="chinook")

    def client(second_sql: str) -> MockLLMClient:
        first = MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) FROM Customer"})])
        first.check_twin = lambda: MockLLMClient([json.dumps({"sql": second_sql})])
        return first

    agree = ask("How many customers?", principal=alice, config=config, catalog=config.catalog,
                client=client("SELECT COUNT(CustomerId) FROM Customer"), review_only=True)
    assert agree.status == "confirm" and len(agree.evidence["gate_fingerprints"]) == 1
    differ = ask("How many customers?", principal=alice, config=config, catalog=config.catalog,
                 client=client("SELECT COUNT(*) FROM Employee"), review_only=True)
    assert differ.status == "clarify" and differ.clarify_code == "unstable_answer"


@requires_chinook
@pytest.mark.parametrize("max_limit", [1000, 10_000])
def test_a_long_list_sorted_two_ways_is_one_answer(monkeypatch, max_limit: int) -> None:
    """2,240 rows, of which the person sees the first 1,000 and is told so. The gate compares whole
    lists: row by row when the catalog lets a query return them all, else by what each one holds."""
    import json

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    config = runtime_config()
    catalog = config.catalog.model_copy(update={"max_limit": max_limit})

    def reply(second_sql: str, first_sql: str = "SELECT InvoiceLineId, UnitPrice FROM InvoiceLine ORDER BY InvoiceLineId"):
        client = MockLLMClient([json.dumps({"sql": first_sql})])
        client.check_twin = lambda: MockLLMClient([json.dumps({"sql": second_sql})])
        return ask("List every invoice line", principal=Principal(principal_id="alice", tenant_id="chinook"),
                   config=config, catalog=catalog, client=client)

    same = reply("SELECT UnitPrice, InvoiceLineId FROM InvoiceLine WHERE InvoiceLineId > 0 ORDER BY InvoiceLineId DESC")
    assert same.status == "ok" and len(same.rows) == 1000 and "truncated" in same.answer
    for other in ("InvoiceLineId, UnitPrice FROM InvoiceLine WHERE InvoiceLineId > 40",
                  "InvoiceLineId, Quantity FROM InvoiceLine", "TrackId, UnitPrice FROM InvoiceLine"):
        assert reply(f"SELECT {other} ORDER BY 1").clarify_code == "unstable_answer"
    # The kernel puts its limit inside such a query too, so what the whole list holds stays unknown.
    inside = "WITH l AS (SELECT UnitPrice FROM InvoiceLine WHERE InvoiceLineId > {}) SELECT UnitPrice FROM l"
    assert reply(inside.format(900), inside.format(0)).clarify_code == "unstable_answer"


@requires_chinook
def test_a_wider_second_reading_is_served_and_named_in_the_evidence(monkeypatch) -> None:
    """The second reading shows the same customers and their ids: its query is the answer."""
    import json

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    config = runtime_config()
    first = MockLLMClient([json.dumps({"sql": "SELECT FirstName FROM Customer WHERE Country = 'Brazil'"})])
    first._model = "first-model"
    twin = MockLLMClient([json.dumps({"sql": "SELECT CustomerId, FirstName FROM Customer WHERE Country = 'Brazil'"})])
    twin._model = "second-model"
    first.check_twin = lambda: twin
    out = ask("Who are the customers in Brazil?", principal=Principal(principal_id="alice", tenant_id="chinook"),
              config=config, catalog=config.catalog, client=first)
    assert out.status == "ok" and "CustomerId" in out.sql and len(out.rows[0]) == 2
    assert out.evidence["model_id"] == "second-model"


def _disagreeing_client():
    """Two readings of "How many in Brazil?" that count different things (PLAN 14.2)."""
    import json

    first = MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Customer WHERE Country = 'Brazil'"})])
    first._model = "first-model"
    twin = MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Invoice WHERE BillingCountry = 'Brazil'"})])
    twin._model = "second-model"
    first.check_twin = lambda: twin
    return first


@requires_chinook
def test_a_refusal_names_what_its_two_readings_disagree_on(monkeypatch, tmp_path) -> None:
    """The person is told what to settle; the trace and the signed evidence keep the kinds only. A row
    filter on one of the tables is not a difference, and one reading without a query is said as such."""
    import json

    from secure_query.kernel.logical_plan import ColumnRef, Eq, LiteralValue

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    config = runtime_config()
    rio_only = Eq(
        op="eq",
        column=ColumnRef(table_id="Invoice", column_id="BillingCity"),
        value=LiteralValue(type="string", value="Rio de Janeiro"),
    )
    scoped = Principal(principal_id="alice", tenant_id="chinook", row_filters=(rio_only,))
    out = ask("How many in Brazil?", principal=scoped, config=config, catalog=config.catalog, client=_disagreeing_client())
    assert out.clarify_code == "unstable_answer" and out.readings == []
    assert (
        "One reading requires that Country is 'Brazil'; the other requires that BillingCountry is 'Brazil'. "
        "Say which you mean and ask again."
    ) in out.clarify_message
    assert "Rio" not in out.clarify_message and "BillingCity" not in out.clarify_message
    assert tuple(out.evidence["readings_differ_on"]) == ("filter",)
    trace = (tmp_path / "trace.jsonl").read_text().splitlines()[-1]
    assert json.loads(trace)["readings_differ_on"] == ["filter"] and "Brazil" not in trace

    client = _disagreeing_client()
    client.check_twin = lambda: MockLLMClient([json.dumps({"cannot_answer": True, "reason": "no"})])
    alone = ask("How many in Brazil?", principal=scoped, config=config, catalog=config.catalog, client=client)
    assert alone.clarify_code == "unstable_answer" and "Only one of two independent readings" in alone.clarify_message


@requires_chinook
def test_disagreeing_readings_are_offered_and_the_pick_is_recorded(monkeypatch, tmp_path) -> None:
    """With SECURE_QUERY_OFFER_READINGS on, a disagreement offers both readings; the one the person
    runs is recorded as their choice of that model's query. Off, the refusal is as before."""
    import json

    from secure_query.api.service import ReviewForbidden, execute_reviewed

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    monkeypatch.setenv("SECURE_QUERY_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    config = runtime_config()
    alice = Principal(principal_id="alice", tenant_id="chinook")
    question = "How many in Brazil?"
    off = ask(question, principal=alice, config=config, catalog=config.catalog, client=_disagreeing_client())
    assert off.clarify_code == "unstable_answer" and off.readings == []
    assert not off.evidence["offered_readings"]

    monkeypatch.setenv("SECURE_QUERY_OFFER_READINGS", "1")
    out = ask(question, principal=alice, config=config, catalog=config.catalog, client=_disagreeing_client())
    assert out.clarify_code == "unstable_answer" and out.refused
    assert [r["model_id"] for r in out.readings] == ["first-model", "second-model"]
    assert "Invoice" in out.readings[1]["sql"] and out.readings[0]["rows"] != out.readings[1]["rows"]
    pick = out.readings[1]["review"]
    assert pick["chosen_from"] == out.trace_id
    # The refusal's trace and evidence name what it showed, by the sql_hash the gate's audit rows carry.
    shown = [r["sql_hash"] for r in out.readings]
    assert list(out.evidence["offered_readings"]) == shown
    traces = {t["trace_id"]: t for t in map(json.loads, (tmp_path / "trace.jsonl").read_text().splitlines())}
    assert traces[out.trace_id]["offered_readings"] == shown and traces[off.trace_id]["offered_readings"] == []
    audited = {json.loads(line)["sql_hash"] for line in (tmp_path / "audit.jsonl").read_text().splitlines()}
    assert len(set(shown)) == 2 and set(shown) <= audited

    ran = execute_reviewed(question, principal=alice, config=config, catalog=config.catalog, **pick)
    assert ran.status == "ok" and ran.rows == out.readings[1]["rows"] and "you chose" in ran.explanation
    assert ran.evidence["chosen_from"] == out.trace_id and ran.evidence["model_id"] == "second-model"
    trace = json.loads((tmp_path / "trace.jsonl").read_text().splitlines()[-1])
    assert trace["chosen_from"] == out.trace_id and trace["model_id"] == "second-model"
    with pytest.raises(ReviewForbidden):  # a pick cannot pass as an ordinary review
        execute_reviewed(question, principal=alice, config=config, catalog=config.catalog,
                         **{**pick, "chosen_from": None, "model_id": None})
    with pytest.raises(ReviewForbidden):  # nor be credited to another refusal
        execute_reviewed(question, principal=alice, config=config, catalog=config.catalog,
                         **{**pick, "chosen_from": off.trace_id})


@requires_chinook
def test_the_answer_is_the_run_the_gate_checked(monkeypatch, tmp_path) -> None:
    """Readings that agree run their query once: that run is the answer and its audit row."""
    import json

    from secure_query.api import service

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    monkeypatch.setenv("SECURE_QUERY_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    config = runtime_config()
    ran: list[tuple[str, str | None]] = []
    execute = service.execute_compiled_query

    def counted(compiled, cfg, **kwargs):
        ran.append((compiled.sql, kwargs.get("question")))
        return execute(compiled, cfg, **kwargs)

    monkeypatch.setattr(service, "execute_compiled_query", counted)
    reply = json.dumps({"sql": "SELECT COUNT(*) AS n FROM Customer"})
    client = MockLLMClient([reply])
    client.check_twin = lambda: MockLLMClient([reply])
    out = ask("How many customers?", principal=Principal(principal_id="alice", tenant_id="chinook"),
              config=config, catalog=config.catalog, client=client)
    assert out.status == "ok" and out.audit["row_count"] == 1
    assert ran == [(out.sql, "How many customers?")]
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(audit) == 1 and audit[0]["question_sha256"] and audit[0]["sql_hash"] == out.audit["sql_hash"]


def test_real_client_supplies_a_sampling_twin_on_the_same_connection() -> None:
    pytest.importorskip("openai")
    from secure_query.planner.llm import CHECK_TEMPERATURE, OpenAIClient

    client = OpenAIClient(api_key="sk-test", provider="openai", model="any-model")
    twin = client.check_twin()
    assert twin is client.check_twin() and twin is not client
    assert twin.temperature == CHECK_TEMPERATURE and client.temperature == 0.0
    assert twin._model == "any-model" and twin._client is client._client


def test_second_reader_can_be_another_model(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("openai")
    from secure_query.planner.llm import OpenAIClient

    monkeypatch.setenv("SECURE_QUERY_CHECK_MODEL", "other-model")
    client = OpenAIClient(api_key="sk-test", provider="openai", model="any-model")
    assert client.check_twin()._model == "other-model" and client._model == "any-model"


def test_default_model_is_checked_by_a_different_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """PLAN 12.1: on OpenAI's own API the default planner model gets a different second reader. It reads
    at temperature 0 (PLAN 17.3); a model that checks itself must sample, or it repeats itself."""
    pytest.importorskip("openai")
    from secure_query.planner.llm import CHECK_TEMPERATURE, DEFAULT_CHECK_MODEL, DEFAULT_MODEL, OpenAIClient

    monkeypatch.delenv("SECURE_QUERY_CHECK_MODEL", raising=False)
    paired = OpenAIClient(api_key="sk-test", provider="openai").check_twin()
    assert paired._model == DEFAULT_CHECK_MODEL and paired.temperature == 0.0
    other_endpoint = OpenAIClient(api_key="sk-test", provider="openai", base_url="http://localhost:9/v1")
    assert other_endpoint.check_twin()._model == DEFAULT_MODEL  # it may not serve the paired model
    assert other_endpoint.check_twin().temperature == CHECK_TEMPERATURE
    local = OpenAIClient(api_key="sk-test", provider="ollama", model=DEFAULT_MODEL, base_url="http://localhost:9/v1")
    assert local.check_twin()._model == DEFAULT_MODEL
    monkeypatch.setenv("SECURE_QUERY_CHECK_MODEL", DEFAULT_MODEL)  # one model, read twice
    assert OpenAIClient(api_key="sk-test", provider="openai").check_twin()._model == DEFAULT_MODEL


@requires_chinook
def test_an_answer_whose_limit_cuts_through_a_tie_says_so(monkeypatch, tmp_path) -> None:
    """An answer that sorts and fills its own LIMIT runs one more statement, which counts the rows
    left out that rank the same as its last row (PLAN P25). The answer, its trace and its Evidence
    Bundle give the count; the rows shown do not change."""
    import json

    monkeypatch.setenv("SECURE_QUERY_BACKEND", "duckdb")
    monkeypatch.setenv("SECURE_QUERY_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    config = runtime_config()

    def answer(limit: int):
        sql = f"SELECT BillingCountry FROM Invoice GROUP BY BillingCountry ORDER BY COUNT(*) DESC LIMIT {limit}"
        client = MockLLMClient([json.dumps({"sql": sql})])
        client.check_twin = lambda: MockLLMClient([json.dumps({"sql": sql})])
        return ask("Which countries have the most invoices?", principal=Principal(principal_id="alice", tenant_id="chinook"),
                   config=config, catalog=config.catalog, client=client)

    tied, clear = answer(3), answer(2)
    assert tied.status == "ok" and [row[0] for row in tied.rows] == ["USA", "Canada", "Brazil"]  # France ties Brazil
    assert "Tie at the limit: 1 more row ranks the same as the last row shown and was left out." in tied.answer
    assert tied.evidence["tied_past_limit"] == 1 and clear.evidence["tied_past_limit"] == 0
    assert "Tie at the limit" not in clear.answer
    traces = {t["trace_id"]: t for t in map(json.loads, (tmp_path / "trace.jsonl").read_text().splitlines())}
    assert traces[tied.trace_id]["tied_past_limit"] == 1 and traces[clear.trace_id]["tied_past_limit"] == 0
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert len(audit) == 4 and sum(a["sql_hash"] == tied.audit["sql_hash"] for a in audit) == 1  # answer, then check
