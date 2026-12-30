"""Minimal HTTP API for secure query.

Identity is never taken from the JSON body. Resolve it from:
  - SECURE_QUERY_AUTH_MODE=dev   (local: env principal)
  - SECURE_QUERY_AUTH_MODE=token (Authorization: Bearer)
  - SECURE_QUERY_AUTH_MODE=header (X-Forwarded-User / X-Databricks-User from SSO)

Execute backend: DuckDB locally, Databricks SQL warehouse, or Postgres.
"""

from __future__ import annotations

import hmac
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from secure_query.api.ops import limiter, metrics, rate_limit_per_minute
from secure_query.api.service import (
    ReviewForbidden,
    ReviewMismatch,
    ask,
    execute_reviewed,
    production_auth_blocked,
)
from secure_query.auth import AuthError, check_auth_config, resolve_principal
from secure_query.engine.databricks import (
    databricks_auth_mode,
    databricks_grant_check,
    missing_catalog_tables,
)
from secure_query.engine.env import load_dotenv
from secure_query.engine.execute import ExecuteOptions, ExecutionError, WarehouseUnavailable
from secure_query.engine.runtime import get_runtime, load_active_catalog
from secure_query.kernel.catalog import production_problems
from secure_query.kernel.signing import evidence_public_key
from secure_query.planner import PlannerError, get_client
from secure_query.planner.suggest import SuggestedQuestion
from secure_query.settings import is_production, setting


def _ui_index() -> Path:

    return Path(__file__).resolve().parent / "static" / "index.html"

log = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    load_dotenv()
    check_auth_config()  # refuse to start with an unsafe auth configuration
    if is_production():
        problems = production_problems(get_runtime().catalog)
        if problems:
            raise RuntimeError("SECURE_QUERY_ENV=production refuses this catalog: " + "; ".join(problems))
    yield


def _package_version() -> str:
    try:
        return pkg_version("secure-query")
    except Exception:  # noqa: BLE001 — uninstalled source tree
        return "0.0.0"


app = FastAPI(
    lifespan=_lifespan,
    title="Secure Query API",
    version=_package_version(),
    description="Governed talk-to-data: model SQL is allowlist-validated and regenerated, never run as written.",
)


_MEASURED_ROUTES = ("/ask", "/ask/review", "/ask/execute")


@app.middleware("http")
async def _request_id_and_metrics(request: Request, call_next):
    """Every response carries X-Request-ID; ask routes are counted and timed."""
    supplied = request.headers.get("x-request-id") or ""
    request_id = supplied if 0 < len(supplied) <= 64 and supplied.isascii() and supplied.isprintable() else uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    route = request.url.path
    if route in _MEASURED_ROUTES:
        metrics.count("secure_query_requests_total", route=route, status=str(response.status_code))
        metrics.observe(route, time.perf_counter() - started)
    return response


@app.get("/metrics", include_in_schema=False)
def metrics_endpoint(authorization: str | None = Header(default=None)) -> PlainTextResponse:
    """Prometheus text. With SECURE_QUERY_METRICS_TOKEN set (production serves none without), needs `Authorization: Bearer <token>`."""
    token = setting("SECURE_QUERY_METRICS_TOKEN")
    if not token and is_production():
        raise HTTPException(status_code=403, detail="set SECURE_QUERY_METRICS_TOKEN to serve metrics in production")
    if token and not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="metrics token required")
    return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str
    review_only: bool = Field(
        default=False,
        description=(
            "If true, return the reviewed query and explain-back without the answer. Read-only "
            "checks still run on the warehouse (value lookups and the two readings the gate compares)."
        ),
    )
    execute: bool = Field(default=True, description="Run SQL after plan validates")
    domain: str | None = Field(
        default=None,
        description="Optional domain id; default is SECURE_QUERY_DOMAIN / chinook",
    )


class AskResponse(BaseModel):
    status: str
    question: str
    explanation: str | None = None
    sql: str | None = None
    answer: str | None = None
    clarify_message: str | None = None
    clarify_code: str | None = None
    refused: bool = False
    audit: dict[str, Any] = Field(default_factory=dict)
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    retrieved_tables: list[str] = Field(default_factory=list)
    suggestions: list[SuggestedQuestion] = Field(default_factory=list)
    column_units: list[str | None] = Field(default_factory=list)
    scale_note: str | None = None
    review: dict[str, Any] | None = Field(
        default=None,
        description="Send back to /ask/execute to run exactly this reviewed query",
    )
    evidence: dict[str, Any] | None = Field(
        default=None,
        description="Signed Evidence Bundle: why this answer or refusal was allowed",
    )
    trace_id: str | None = None
    readings: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "When two readings disagree and SECURE_QUERY_OFFER_READINGS is on: each reading's SQL, "
            "first rows and review. Send the chosen one's review to /ask/execute to run it"
        ),
    )


class ExecuteRequest(BaseModel):
    """The `review` payload from /ask/review. Re-validated server-side; no LLM call."""

    model_config = ConfigDict(extra="forbid")

    plan_hash: str
    sql: str
    signature: str = ""
    question: str = ""
    domain: str | None = None
    chosen_from: str | None = Field(
        default=None, description="Part of a reading's signed review; return it unchanged"
    )
    model_id: str | None = Field(
        default=None, description="Part of a reading's signed review; return it unchanged"
    )


def _outcome_to_response(outcome) -> AskResponse:
    metrics.count("secure_query_asks_total", status=outcome.status, code=outcome.clarify_code or "none")
    return AskResponse(
        status=outcome.status,
        question=outcome.question,
        explanation=outcome.explanation,
        sql=outcome.sql,
        answer=outcome.answer,
        clarify_message=outcome.clarify_message,
        clarify_code=outcome.clarify_code,
        refused=outcome.refused,
        audit=outcome.audit,
        columns=outcome.columns,
        rows=outcome.rows,
        retrieved_tables=outcome.retrieved_tables,
        suggestions=list(outcome.suggestions),
        column_units=list(outcome.column_units),
        scale_note=outcome.scale_note,
        review=outcome.review,
        evidence=outcome.evidence,
        trace_id=outcome.trace_id,
        readings=outcome.readings,
    )


@app.exception_handler(ExecutionError)
def _execution_failed(_request: Request, exc: ExecutionError) -> JSONResponse:
    """Database error text (table names, paths) stays in the server log and audit."""
    log.warning("execute failed (audit_id=%s): %s", exc.audit_id, exc)
    reference = f" Reference: {exc.audit_id}" if exc.audit_id else ""
    said = "The query could not be executed."
    if isinstance(exc, WarehouseUnavailable):
        said = "The data warehouse is not available right now, so the question was not answered. Try again later."
    return JSONResponse(status_code=503, content={"detail": said + reference})


@app.exception_handler(PlannerError)
def _planner_failed(_request: Request, exc: PlannerError) -> JSONResponse:
    reference = uuid.uuid4().hex
    log.error("planner failed (reference=%s): %s", reference, exc)
    return JSONResponse(
        status_code=502,
        content={"detail": f"The query planner is unavailable. Reference: {reference}"},
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_ui_index())


@app.get("/health")
def health() -> dict[str, str]:
    config = get_runtime()
    return {"status": "ok", "backend": config.backend}


@app.get("/ready")
def ready() -> dict[str, str | bool]:
    """Unauthenticated: reports readiness only, never the tenant or file paths."""
    blocked = production_auth_blocked()
    if blocked:
        raise HTTPException(status_code=503, detail=blocked)
    config = get_runtime()
    if config.backend == "duckdb" and not config.duckdb_path.exists():
        log.error("DuckDB file missing at %s", config.duckdb_path)
        raise HTTPException(status_code=503, detail="database not available")
    body: dict[str, str | bool] = {"status": "ready", "backend": config.backend}
    if config.backend == "databricks":
        # Checks run as the service token. Its grants matter only when it is the identity
        # that executes (shared); in user mode each person's own token and Unity Catalog decide.
        shared = databricks_auth_mode() == "shared"
        service_token = bool(os.environ.get("DATABRICKS_TOKEN") or os.environ.get("DATABRICKS_ACCESS_TOKEN"))
        try:
            missing = missing_catalog_tables([t.name for t in config.catalog.tables]) if service_token else []
            grants = databricks_grant_check() if shared else {"status": "per_user", "detail": ""}
        except Exception as exc:  # noqa: BLE001 — readiness must answer, not crash
            log.error("databricks readiness check failed: %s", exc)
            raise HTTPException(status_code=503, detail="warehouse check failed") from exc
        if missing:
            log.error("approved tables missing from the warehouse schema: %s", ", ".join(missing))
            raise HTTPException(status_code=503, detail="the approved catalog does not match the warehouse schema")
        body["databricks_grants"] = grants["status"]
        if grants["status"] == "write_privileges":
            log.error("databricks grant check: %s", grants["detail"])
            raise HTTPException(
                status_code=503, detail="warehouse principal has write privileges; expected SELECT-only"
            )
    return body


def _principal_and_catalog(
    request: Request,
    domain: str | None,
    authorization: str | None,
    x_forwarded_user: str | None,
    x_databricks_user: str | None,
    x_databricks_access_token: str | None = None,
):
    blocked = production_auth_blocked()
    if blocked:
        raise HTTPException(status_code=503, detail=blocked)
    try:
        principal = resolve_principal(
            authorization=authorization,
            forwarded_user=x_forwarded_user or x_databricks_user,
            client_host=request.client.host if request.client else None,
            # Databricks Apps forwards the caller's token in this header and sets it itself, so it
            # wins over one the client sent.
            warehouse_token=request.headers.get("x-forwarded-access-token") or x_databricks_access_token,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    wait = limiter.retry_after(f"{principal.tenant_id}:{principal.principal_id}", rate_limit_per_minute())
    if wait > 0:
        metrics.count("secure_query_rate_limited_total")
        raise HTTPException(
            status_code=429,
            detail="Too many requests; try again shortly.",
            headers={"Retry-After": str(max(1, round(wait)))},
        )
    config = get_runtime()
    catalog = config.catalog
    if domain:
        try:
            catalog = load_active_catalog(domain)
        except (KeyError, RuntimeError) as exc:  # not registered, or not in this warehouse
            log.warning("domain refused: %s", exc)
            raise HTTPException(status_code=404, detail="unknown domain") from exc
        # The start checks the default catalog only; every other one answers to the same rules.
        if is_production() and (problems := production_problems(catalog)):
            log.error("domain %r refused in production: %s", domain, "; ".join(problems))
            raise HTTPException(status_code=503, detail="this domain's catalog is not approved for production")
    return principal, config, catalog


def _run_ask(
    request: Request,
    req: AskRequest,
    authorization: str | None,
    x_forwarded_user: str | None,
    x_databricks_user: str | None,
    x_databricks_access_token: str | None = None,
) -> AskResponse:
    principal, config, catalog = _principal_and_catalog(
        request,
        req.domain,
        authorization,
        x_forwarded_user,
        x_databricks_user,
        x_databricks_access_token,
    )
    outcome = ask(
        req.question,
        principal=principal,
        config=config,
        catalog=catalog,
        client=get_client(),
        review_only=req.review_only,
        execute=req.execute,
        options=ExecuteOptions(audit_path=config.audit_path),
    )
    return _outcome_to_response(outcome)


@app.get("/evidence/public-key")
def evidence_key() -> dict[str, str]:
    """The public key that verifies Evidence Bundles; 404 when bundles are HMAC-signed."""
    key = evidence_public_key()
    if key is None:
        raise HTTPException(status_code=404, detail="evidence is HMAC-signed; no public key is configured")
    return key


@app.post("/ask", response_model=AskResponse)
def ask_endpoint(
    request: Request,
    req: AskRequest,
    authorization: str | None = Header(default=None),
    x_forwarded_user: str | None = Header(default=None),
    x_databricks_user: str | None = Header(default=None),
    x_databricks_access_token: str | None = Header(default=None),
) -> AskResponse:
    return _run_ask(
        request,
        req,
        authorization,
        x_forwarded_user,
        x_databricks_user,
        x_databricks_access_token,
    )


@app.post("/ask/review", response_model=AskResponse)
def ask_review(
    request: Request,
    req: AskRequest,
    authorization: str | None = Header(default=None),
    x_forwarded_user: str | None = Header(default=None),
    x_databricks_user: str | None = Header(default=None),
    x_databricks_access_token: str | None = Header(default=None),
) -> AskResponse:
    """Plan and check a question for review; the answer comes from /ask/execute.

    Not a dry run: the gate compares the results of two readings, so read-only queries run
    on the warehouse as the caller. Only the answer rows are withheld; when the readings
    disagree and SECURE_QUERY_OFFER_READINGS is on, each one's first rows are shown so the
    person can choose.
    """
    req = req.model_copy(update={"review_only": True, "execute": False})
    return _run_ask(
        request,
        req,
        authorization,
        x_forwarded_user,
        x_databricks_user,
        x_databricks_access_token,
    )


@app.post("/ask/execute", response_model=AskResponse)
def ask_execute(
    request: Request,
    req: ExecuteRequest,
    authorization: str | None = Header(default=None),
    x_forwarded_user: str | None = Header(default=None),
    x_databricks_user: str | None = Header(default=None),
    x_databricks_access_token: str | None = Header(default=None),
) -> AskResponse:
    """Run the query reviewed via /ask/review. 409 if it no longer compiles to plan_hash."""
    principal, config, catalog = _principal_and_catalog(
        request,
        req.domain,
        authorization,
        x_forwarded_user,
        x_databricks_user,
        x_databricks_access_token,
    )
    try:
        outcome = execute_reviewed(
            req.question,
            principal=principal,
            config=config,
            catalog=catalog,
            plan_hash=req.plan_hash,
            sql=req.sql,
            signature=req.signature,
            options=ExecuteOptions(audit_path=config.audit_path),
            chosen_from=req.chosen_from,
            model_id=req.model_id,
        )
    except ReviewForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ReviewMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _outcome_to_response(outcome)
