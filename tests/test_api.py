"""HTTP API identity is server-side, never taken from the JSON body."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from secure_query.api import app
from secure_query.planner import MockLLMClient


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "dev")
    monkeypatch.setenv("SECURE_QUERY_PRINCIPAL_ID", "demo-user")
    monkeypatch.setenv("SECURE_QUERY_TENANT_ID", "chinook")
    monkeypatch.delenv("SECURE_QUERY_ALLOWED_TABLES", raising=False)
    monkeypatch.delenv("SECURE_QUERY_PRINCIPALS_FILE", raising=False)
    monkeypatch.delenv("SECURE_QUERY_API_TOKENS", raising=False)
    monkeypatch.setattr("secure_query.api.http.get_client", lambda: MockLLMClient())
    return TestClient(app)


def test_health(client: TestClient) -> None:
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["backend"] == "duckdb"


def test_ready_and_ui(client: TestClient) -> None:
    ready = client.get("/ready")
    assert ready.status_code in {200, 503}
    page = client.get("/")
    assert page.status_code == 200
    assert b"Secure Query" in page.content
    assert b"Review plan" in page.content
    assert b"the model never writes SQL" in page.content


def test_ask_confirm_endpoint(client: TestClient) -> None:
    response = client.post("/ask/review", json={"question": "revenue by country"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"confirm", "clarify"}
    assert body["audit"]["principal_id"] == "demo-user"


def test_ask_rejects_forged_principal_fields(client: TestClient) -> None:
    response = client.post(
        "/ask",
        json={
            "question": "revenue by country",
            "principal_id": "admin",
            "tenant_id": "other-tenant",
            "allowed_tables": ["Employee"],
            "review_only": True,
        },
    )
    assert response.status_code == 422


def test_ask_confirm_uses_server_identity(client: TestClient) -> None:
    response = client.post(
        "/ask",
        json={"question": "revenue by country", "review_only": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["audit"]["principal_id"] == "demo-user"
    assert body["audit"]["tenant_id"] == "chinook"
    assert body["status"] in {"confirm", "ok", "clarify"}
    assert "clarify_code" in body
    assert "suggestions" in body


def test_token_mode_rejects_missing_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "token")
    monkeypatch.setenv(
        "SECURE_QUERY_API_TOKENS",
        json.dumps({"secret": {"principal_id": "alice", "allowed_tables": ["Invoice"]}}),
    )
    monkeypatch.delenv("SECURE_QUERY_PRINCIPALS_FILE", raising=False)
    monkeypatch.setattr("secure_query.api.http.get_client", lambda: MockLLMClient())
    response = TestClient(app).post("/ask", json={"question": "hi", "review_only": True})
    assert response.status_code == 401


def test_health_reports_databricks_backend(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from secure_query.demo.chinook import sample_catalog

    catalog = tmp_path / "catalog.json"
    catalog.write_text(sample_catalog().model_copy(update={"tenant_id": "file"}).model_dump_json())
    monkeypatch.setenv("SECURE_QUERY_CATALOG_FILE", str(catalog))
    monkeypatch.setenv("SECURE_QUERY_BACKEND", "databricks")
    monkeypatch.setenv("DATABRICKS_HOST", "https://dbc.example.com")
    monkeypatch.setenv("DATABRICKS_HTTP_PATH", "/sql/1.0/warehouses/abc")
    monkeypatch.setenv("DATABRICKS_TOKEN", "pat")
    body = TestClient(app).get("/health").json()
    assert body["backend"] == "databricks"


def test_token_mode_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "token")
    monkeypatch.setenv(
        "SECURE_QUERY_API_TOKENS",
        json.dumps(
            {
                "secret": {
                    "principal_id": "alice",
                    "tenant_id": "chinook",
                    "allowed_tables": ["Invoice", "Customer"],
                }
            }
        ),
    )
    monkeypatch.delenv("SECURE_QUERY_PRINCIPALS_FILE", raising=False)
    monkeypatch.setattr("secure_query.api.http.get_client", lambda: MockLLMClient())
    response = TestClient(app).post(
        "/ask",
        headers={"Authorization": "Bearer secret"},
        json={"question": "revenue by country", "review_only": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["audit"]["principal_id"] == "alice"
    assert body["status"] in {"confirm", "ok", "clarify"}


@pytest.mark.parametrize("path", ["/ask", "/ask/review", "/ask/execute"])
def test_the_callers_warehouse_token_reaches_the_query(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Databricks Apps forwards the caller's token as X-Forwarded-Access-Token (PLAN 19.1); other
    gateways send X-Databricks-Access-Token. The platform's wins; without either there is none,
    and execute_databricks refuses instead of using the service's own."""
    seen = []

    def record(question, *, principal, **_):
        seen.append(principal.warehouse_token)
        raise fastapi.HTTPException(status_code=418)

    monkeypatch.setattr("secure_query.api.http.ask", record)
    monkeypatch.setattr("secure_query.api.http.execute_reviewed", record)
    body = {"question": "revenue by country"} | ({"plan_hash": "h", "sql": "SELECT 1"} if path == "/ask/execute" else {})
    apps, gateway = {"X-Forwarded-Access-Token": "apps"}, {"X-Databricks-Access-Token": "gateway"}
    for headers in (apps, gateway, apps | gateway, {}):
        assert client.post(path, json=body, headers=headers).status_code == 418
    assert seen == ["apps", "gateway", "apps", None]


def _sql_json(group_column: str) -> str:
    return json.dumps(
        {"sql": f'SELECT "{group_column}", COUNT(*) AS invoice_count FROM "Invoice" '
                f'GROUP BY "{group_column}" ORDER BY invoice_count DESC LIMIT 100'}
    )


class _NoPlanner:
    """Run must not re-plan: any LLM call fails the test (and would return plan B)."""

    provider = "mock"

    def complete(self, messages):
        raise AssertionError("/ask/execute called the planner")


def test_run_executes_the_reviewed_plan_not_a_replan(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secure_query.demo.load_chinook import DUCKDB_PATH

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    question = "How many invoices per billing country?"
    monkeypatch.setattr(
        "secure_query.api.http.get_client",
        lambda: MockLLMClient([_sql_json("BillingCountry")]),
    )
    reviewed = client.post("/ask/review", json={"question": question}).json()
    assert reviewed["status"] == "confirm", reviewed
    review = reviewed["review"]
    assert review["plan_hash"] == reviewed["audit"]["plan_hash"]

    # A second planner call would now produce a different plan (BillingCity) —
    # and any planner call at all fails the test.
    monkeypatch.setattr(
        "secure_query.api.http.get_client",
        lambda: MockLLMClient([_sql_json("BillingCity")]),
    )
    monkeypatch.setattr("secure_query.api.service.plan_sql_question", _NoPlanner().complete)
    ran = client.post("/ask/execute", json={**review, "question": question})
    assert ran.status_code == 200, ran.text
    body = ran.json()
    assert body["status"] == "ok"
    assert body["audit"]["plan_hash"] == review["plan_hash"]
    assert body["sql"] == reviewed["sql"]
    assert "BillingCity" not in body["sql"]


def test_execute_rejects_a_plan_that_differs_from_the_review(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "secure_query.api.http.get_client",
        lambda: MockLLMClient([_sql_json("BillingCountry")]),
    )
    review = client.post(
        "/ask/review", json={"question": "How many invoices per billing country?"}
    ).json()["review"]
    tampered = json.loads(_sql_json("BillingCity"))["sql"]
    response = client.post("/ask/execute", json={**review, "sql": tampered})
    assert response.status_code == 403  # the signature covers the reviewed SQL


def test_execute_refuses_sql_the_server_did_not_review(client: TestClient) -> None:
    """Review probe: caller-written SQL with its own plan_hash must not run."""
    from secure_query.engine.runtime import get_runtime
    from secure_query.kernel.sql_validate import validate_sql

    sql = "SELECT BillingCity, SUM(Total) AS t FROM Invoice GROUP BY BillingCity ORDER BY t DESC LIMIT 3"
    plan_hash = validate_sql(sql, get_runtime().catalog).compiled.plan_hash
    for signature in ("", "0" * 64):
        response = client.post("/ask/execute", json={"plan_hash": plan_hash, "sql": sql, "signature": signature})
        assert response.status_code == 403


def test_review_is_bound_to_the_principal_it_was_issued_to(monkeypatch: pytest.MonkeyPatch) -> None:
    from secure_query.api.service import ReviewForbidden, execute_reviewed, sign_review
    from secure_query.auth import Principal
    from secure_query.engine.runtime import get_runtime

    alice = Principal(principal_id="alice", tenant_id="chinook")
    bob = Principal(principal_id="bob", tenant_id="chinook")
    review = {"plan_hash": "sql:x", "sql": "SELECT 1"}
    config = get_runtime()
    with pytest.raises(ReviewForbidden):
        execute_reviewed(
            "q", principal=bob, config=config, catalog=config.catalog, signature=sign_review(review, alice),
            plan_hash="sql:x", sql="SELECT 1",
        )


def test_sql_path_run_reuses_the_reviewed_sql(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secure_query.demo.load_chinook import DUCKDB_PATH

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    monkeypatch.setattr(
        "secure_query.api.http.get_client",
        lambda: MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) AS n FROM Invoice"})]),
    )
    reviewed = client.post("/ask/review", json={"question": "How many invoices are there?"}).json()
    review = reviewed["review"]
    assert review["sql"] and set(review) == {"plan_hash", "sql", "signature"}
    monkeypatch.setattr("secure_query.api.http.get_client", lambda: _NoPlanner())
    body = client.post("/ask/execute", json={**review, "question": "How many invoices are there?"}).json()
    assert body["status"] == "ok" and body["audit"]["plan_hash"] == review["plan_hash"]


def test_two_asks_share_one_llm_client_and_one_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    from secure_query.engine import runtime as runtime_module
    from secure_query.planner import llm

    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "dev")
    monkeypatch.setenv("SECURE_QUERY_TENANT_ID", "chinook")
    built = {"client": 0, "runtime": 0}
    real_runtime = runtime_module.runtime_config

    def count_client():
        built["client"] += 1
        return MockLLMClient()

    def count_runtime():
        built["runtime"] += 1
        return real_runtime()

    monkeypatch.setattr(llm, "default_client", count_client)
    monkeypatch.setattr(runtime_module, "runtime_config", count_runtime)
    client = TestClient(app)
    for _ in range(2):
        assert client.post("/ask/review", json={"question": "revenue by country"}).status_code == 200
    assert built == {"client": 1, "runtime": 1}
    assert runtime_module.get_runtime() is runtime_module.get_runtime()


def test_a_warehouse_that_is_down_is_said_to_be_down(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from secure_query.engine.execute import WarehouseUnavailable

    def down(*_a, **_k):
        raise WarehouseUnavailable("BAD_REQUEST: host adb-1.example")

    monkeypatch.setattr("secure_query.api.http.ask", down)
    response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 503 and "not available" in response.json()["detail"] and "adb" not in response.text


def test_execute_errors_reach_the_client_without_database_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2: the client gets a generic message and the audit reference, never DB detail."""
    from secure_query.engine.execute import ExecutionError

    def boom(*_a, **_k):
        raise ExecutionError(
            'Catalog Error: Table with name "SecretPayroll" does not exist at /srv/data/x.duckdb',
            audit_id="abc123",
        )

    monkeypatch.setattr("secure_query.api.http.ask", boom)
    response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "abc123" in detail
    assert "SecretPayroll" not in detail and "/srv" not in detail


def test_planner_failure_is_a_502_not_a_traceback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secure_query.planner import PlannerError

    def down(*_a, **_k):
        raise PlannerError("LLM request failed (openai gpt): Error code: 401 - invalid_api_key")

    monkeypatch.setattr("secure_query.api.http.ask", down)
    response = client.post("/ask/review", json={"question": "anything"})
    assert response.status_code == 502
    assert "invalid_api_key" not in response.json()["detail"]


def test_ready_does_not_name_the_tenant(client: TestClient) -> None:
    body = client.get("/ready").json()
    assert "catalog_tenant" not in body and "chinook" not in json.dumps(body)


def test_ready_reports_the_databricks_grant_check(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H7: a warehouse principal with write privileges is not ready."""
    from secure_query.engine import runtime as runtime_module

    config = runtime_module.runtime_config()
    monkeypatch.setattr(
        "secure_query.api.http.get_runtime", lambda: config.__class__(**{**config.__dict__, "backend": "databricks"})
    )
    monkeypatch.setenv("SECURE_QUERY_DATABRICKS_AUTH", "shared")
    monkeypatch.setenv("DATABRICKS_TOKEN", "pat")
    monkeypatch.setattr("secure_query.api.http.missing_catalog_tables", lambda tables: [])
    monkeypatch.setattr(
        "secure_query.api.http.databricks_grant_check",
        lambda: {"status": "select_only", "detail": "svc: SELECT"},
    )
    assert client.get("/ready").json()["databricks_grants"] == "select_only"
    monkeypatch.setattr(
        "secure_query.api.http.databricks_grant_check",
        lambda: {"status": "write_privileges", "detail": "svc has MODIFY on main.sales"},
    )
    response = client.get("/ready")
    assert response.status_code == 503 and "MODIFY" not in response.text


def test_ready_checks_the_catalog_against_the_warehouse(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """In user mode the service token's grants say nothing; the tables must still be there."""
    from secure_query.engine import runtime as runtime_module

    config = runtime_module.runtime_config()
    monkeypatch.setattr(
        "secure_query.api.http.get_runtime", lambda: config.__class__(**{**config.__dict__, "backend": "databricks"})
    )
    monkeypatch.setenv("SECURE_QUERY_DATABRICKS_AUTH", "user")
    monkeypatch.setenv("DATABRICKS_TOKEN", "pat")
    monkeypatch.setattr("secure_query.api.http.databricks_grant_check", lambda: 1 / 0)  # never called in user mode
    monkeypatch.setattr("secure_query.api.http.missing_catalog_tables", lambda tables: [])
    assert client.get("/ready").json()["databricks_grants"] == "per_user"
    monkeypatch.setattr("secure_query.api.http.missing_catalog_tables", lambda tables: ["Invoice"])
    response = client.get("/ready")
    assert response.status_code == 503 and "Invoice" not in response.text


def test_signed_review_expires_and_survives_key_rotation(monkeypatch) -> None:
    import time

    import pytest

    from secure_query.api.service import ReviewForbidden, sign_review, verify_review
    from secure_query.auth import Principal

    alice = Principal(principal_id="alice", tenant_id="t")
    review = {"plan_hash": "abc", "sql": "SELECT 1"}
    monkeypatch.setenv("SECURE_QUERY_REVIEW_SECRET", "old-secret-old-secret-old-secret-123")
    signature = sign_review(review, alice)
    verify_review(review, alice, signature)

    expired = sign_review(review, alice, now=time.time() - 3600)
    with pytest.raises(ReviewForbidden, match="expired"):
        verify_review(review, alice, expired)
    later, _, digest = signature.partition(".")
    with pytest.raises(ReviewForbidden):  # the expiry is inside the signature
        verify_review(review, alice, f"{int(later) + 9999}.{digest}")

    monkeypatch.setenv("SECURE_QUERY_REVIEW_SECRET", "new-secret-new-secret-new-secret-456")
    with pytest.raises(ReviewForbidden):
        verify_review(review, alice, signature)
    monkeypatch.setenv("SECURE_QUERY_REVIEW_SECRET_PREVIOUS", "old-secret-old-secret-old-secret-123")
    verify_review(review, alice, signature)


def test_a_reading_offered_on_review_runs_through_execute(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLAN 14.2 over HTTP: /ask/review offers both readings with their first rows, and
    /ask/execute runs the one sent back, naming the refusal it was chosen from."""
    from secure_query.demo.load_chinook import DUCKDB_PATH
    from tests.test_service import _disagreeing_client

    if not DUCKDB_PATH.exists():
        pytest.skip("sample DB not built")
    monkeypatch.setenv("SECURE_QUERY_OFFER_READINGS", "1")
    monkeypatch.setattr("secure_query.api.http.get_client", _disagreeing_client)
    reviewed = client.post("/ask/review", json={"question": "How many in Brazil?"}).json()
    assert reviewed["clarify_code"] == "unstable_answer" and len(reviewed["readings"]) == 2
    assert all(r["rows"] for r in reviewed["readings"])
    ran = client.post("/ask/execute", json={**reviewed["readings"][0]["review"], "question": "How many in Brazil?"})
    assert ran.status_code == 200, ran.text
    body = ran.json()
    assert body["rows"] == reviewed["readings"][0]["rows"]
    assert body["evidence"]["chosen_from"] == reviewed["trace_id"] and body["evidence"]["model_id"] == "first-model"


def test_text_no_server_signed_is_refused_not_a_crash(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    for signature in ("9999999999.\u00e9", "\u00b2.aa", "9" * 5000 + ".aa", ".", ""):
        sent = {"plan_hash": "x", "sql": "SELECT 1", "signature": signature}
        assert client.post("/ask/execute", json=sent).status_code == 403
    monkeypatch.setenv("SECURE_QUERY_METRICS_TOKEN", "t")
    assert client.get("/metrics", headers={"authorization": "Bearer \u00e9".encode("latin-1")}).status_code == 401


def test_production_holds_every_domain_to_the_same_rules(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from secure_query.demo.chinook import sample_catalog

    sample = sample_catalog()
    approval = {"version": "1", "approved_by": "owner", "approved_at": "2026-01-01"}
    for name, signed in (("draft", None), ("signed", approval)):
        body = {**json.loads(sample.model_dump_json()), "approval": signed}
        (tmp_path / f"{name}.json").write_text(json.dumps(body))
    monkeypatch.setenv("SECURE_QUERY_DOMAINS", ",".join(f"{n}:{tmp_path / n}.json" for n in ("draft", "signed")))
    monkeypatch.setenv("SECURE_QUERY_ENV", "production")
    monkeypatch.setenv("SECURE_QUERY_AUTH_MODE", "token")
    monkeypatch.setenv("SECURE_QUERY_API_TOKENS", json.dumps({"tok": {"principal_id": "p", "tenant_id": sample.tenant_id, "allowed_tables": None}}))
    ask = lambda domain: client.post(  # noqa: E731
        "/ask/review", json={"question": "revenue by country", "domain": domain}, headers={"authorization": "Bearer tok"}
    )
    assert ask("draft").status_code == ask("chinook").status_code == 503  # the sample is not approved either
    assert ask("signed").status_code == 200
    unknown = ask("nope")
    assert unknown.status_code == 404 and "signed" not in unknown.text
    monkeypatch.delenv("SECURE_QUERY_METRICS_TOKEN", raising=False)
    assert client.get("/metrics").status_code == 403


@pytest.mark.parametrize("backend", ["duckdb", "postgres"])
def test_an_outage_is_said_and_traced_on_every_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str) -> None:
    from secure_query.api.service import ask
    from secure_query.auth import Principal
    from secure_query.demo.chinook import sample_catalog
    from secure_query.engine.execute import WarehouseUnavailable
    from secure_query.engine.runtime import RuntimeConfig
    from secure_query.planner import MockLLMClient

    if backend == "postgres":
        pytest.importorskip("psycopg")
    sql = json.dumps({"sql": 'SELECT COUNT(*) AS n FROM "Customer"'})

    class Two(MockLLMClient):
        def check_twin(self):
            return MockLLMClient([sql])

    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    catalog = sample_catalog().model_copy(update={"sql_dialect": backend})
    config = RuntimeConfig(backend, catalog, tmp_path / "a.jsonl", tmp_path / "none.duckdb", "postgresql://u:p@127.0.0.1:1/x")
    with pytest.raises(WarehouseUnavailable):
        ask("How many customers?", principal=Principal("p", catalog.tenant_id), config=config, catalog=catalog, client=Two([sql]))
    line = json.loads((tmp_path / "trace.jsonl").read_text())
    assert (line["status"], line["clarify_code"], line["principal_id"]) == ("error", "warehouse_unavailable", "p")
