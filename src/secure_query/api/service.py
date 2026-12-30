"""Single ask pipeline used by the HTTP API and CLI.

Identity is resolved by the caller. This module never reads principal fields
from the question payload.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from secure_query.api.respond import (
    format_result_value,
    format_template_answer,
    money_scale_note,
    result_column_units,
)
from secure_query.auth import (
    Principal,
    audit_principal_fields,
    catalog_for_principal,
)
from secure_query.engine.execute import ExecuteOptions, ExecutionError, ExecutionResult, WarehouseUnavailable
from secure_query.engine.runtime import RuntimeConfig, execute_compiled_query
from secure_query.kernel.catalog import Catalog
from secure_query.kernel.errors import SqlValidationFailed
from secure_query.kernel.evidence import SQL_PATH_CHECKS, build_evidence
from secure_query.kernel.limits import TIE_LOOKAHEAD, tied_past_limit
from secure_query.kernel.query import CompiledQuery
from secure_query.kernel.signing import mac, mac_matches
from secure_query.kernel.sql_validate import validate_sql
from secure_query.kernel.trace import (
    TraceTimer,
    catalog_hash,
    make_trace,
    result_fingerprint,
    write_trace,
)
from secure_query.planner import LLMClient, PlannerError, get_client
from secure_query.planner.clarify import (
    ClarifyCode,
    ambiguous_metrics,
    looks_like_sql_statement,
    question_too_long,
)
from secure_query.planner.confidence import confidence_threshold, link_tables, low_confidence_message
from secure_query.planner.result import PlannerResult
from secure_query.planner.retrieve import prompt_catalog_and_hint, retrieve_k_from_env, retrieve_tables
from secure_query.planner.sql_plan import plan_sql_question
from secure_query.planner.suggest import SuggestedQuestion, suggest_questions
from secure_query.settings import flag, is_production, setting


@dataclass
class AskOutcome:
    """Normalized result of one ask (confirm, execute, or clarify)."""

    status: Literal["ok", "confirm", "clarify"]
    question: str
    explanation: str | None = None
    sql: str | None = None
    answer: str | None = None
    clarify_message: str | None = None
    clarify_code: ClarifyCode | None = None
    refused: bool = False
    audit: dict[str, Any] = field(default_factory=dict)
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    retrieved_tables: list[str] = field(default_factory=list)
    suggestions: list[SuggestedQuestion] = field(default_factory=list)
    column_units: list[str | None] = field(default_factory=list)
    scale_note: str | None = None
    compiled: CompiledQuery | None = None
    review: dict[str, Any] | None = None
    """What /ask/execute needs to run exactly this query: plan_hash and the model's
    source SQL, before row filters."""
    trace_id: str | None = None
    evidence: dict[str, Any] | None = None
    readings: list[dict[str, Any]] = field(default_factory=list)
    """On an `unstable_answer` refusal with SECURE_QUERY_OFFER_READINGS on: the readings that
    disagreed, each with its query, first rows and a signed review that /ask/execute runs."""


class ReviewMismatch(Exception):
    """The artifact sent to execute no longer compiles to the reviewed plan_hash."""


class ReviewForbidden(Exception):
    """The review was not issued by this server for this principal (bad or missing signature)."""


def review_ttl_seconds() -> int:
    """How long a signed review may be executed (SECURE_QUERY_REVIEW_TTL_SECONDS, default 15 minutes)."""
    return int(os.environ.get("SECURE_QUERY_REVIEW_TTL_SECONDS") or 900)


def _review_message(review: dict[str, Any], principal: Principal, expires_at: int) -> str:
    return json.dumps(
        [
            principal.principal_id,
            principal.tenant_id,
            expires_at,
            {k: v for k, v in review.items() if k != "signature"},
        ],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def sign_review(review: dict[str, Any], principal: Principal, *, now: float | None = None) -> str:
    """`<expires_at>.<hmac>` binding a review to the principal it was issued to, for a limited time.

    /ask/execute recomputes plan_hash from the artifact it is sent, so the hash alone
    cannot tell a reviewed query from one the caller wrote; the signature can.
    """
    expires_at = int((time.time() if now is None else now) + review_ttl_seconds())
    return f"{expires_at}.{mac(_review_message(review, principal, expires_at))}"


def verify_review(review: dict[str, Any], principal: Principal, signature: str) -> None:
    """Raise ReviewForbidden unless this server signed `review` for `principal` and it has not expired."""
    expires, _, digest = (signature or "").partition(".")
    if not re.fullmatch(r"[0-9]{1,12}", expires) or not mac_matches(_review_message(review, principal, int(expires)), digest):
        raise ReviewForbidden("review was not issued by this server for this principal")
    if int(expires) < time.time():
        raise ReviewForbidden("review has expired; ask again and confirm the new review")


# Value lookups that ground the SQL planner's string literals: small and fast.
_PROBE_OPTIONS = ExecuteOptions(max_rows=50, timeout_seconds=5.0)
_SQL_EXPLANATION = "Model-written SQL, validated and rewritten against the approved catalog"
_CHOSEN_EXPLANATION = (
    "The reading you chose after two readings of the question disagreed: model-written SQL, "
    "validated and rewritten against the approved catalog"
)
_READING_ROWS = 5


def readings_offered() -> bool:
    """SECURE_QUERY_OFFER_READINGS: when two readings disagree, show both for the person to choose."""
    return flag("SECURE_QUERY_OFFER_READINGS")


def _offer(
    planned: PlannerResult, models: tuple[str | None, str | None]
) -> list[tuple[CompiledQuery, str, str | None]]:
    """The readings that disagreed and wrote a query: each one's compiled query, its SQL as the
    model wrote it, and the model."""
    pairs = ((planned.blocked, planned.source_sql), (planned.second_blocked, planned.second_source_sql))
    return [(compiled, sql, model) for (compiled, sql), model in zip(pairs, models) if compiled is not None and sql]


def _readings(
    offer: list[tuple[CompiledQuery, str, str | None]],
    runs: dict[str, ExecutionResult],
    principal: Principal,
    refusal_id: str,
) -> list[dict[str, Any]]:
    """The readings for the person to choose between: each one's query, the first rows of the run
    the gate compared, and a review signed with the refusal's trace id, so the answer a person
    runs is recorded as their choice. The refusal's trace and evidence name them by sql_hash."""
    offered: list[dict[str, Any]] = []
    for compiled, sql, model_id in offer:
        run = runs.get(compiled.sql_hash)
        review = {"plan_hash": compiled.plan_hash, "sql": sql, "chosen_from": refusal_id, "model_id": model_id}
        review["signature"] = sign_review(review, principal)
        offered.append({
            "sql": compiled.sql,
            "sql_hash": compiled.sql_hash,
            "model_id": model_id,
            "columns": list(run.columns) if run else [],
            "rows": [[format_result_value(c) for c in row] for row in run.rows[:_READING_ROWS]] if run else [],
            "row_count": len(run.rows) if run else None,
            "truncated": run.truncated if run else False,
            "review": review,
        })
    return offered


def _client_model_id(client: LLMClient | None) -> str | None:
    if client is None:
        return None
    model = getattr(client, "_model", None)
    if isinstance(model, str) and model:
        return model
    provider = getattr(client, "provider", None)
    return str(provider) if provider else None


@dataclass
class _Asked:
    """One question on its way: who asks, where it runs, and what every record of it says."""

    question: str
    principal: Principal
    config: RuntimeConfig
    model_id: str | None = None
    scoped: Catalog | None = None
    """The caller's part of the catalog, once it is known."""
    retrieved: list[str] = field(default_factory=list)
    timer: TraceTimer = field(default_factory=TraceTimer)

    def record(
        self,
        kind: Literal["ok", "confirm", "refuse"],
        *,
        compiled: CompiledQuery | None = None,
        refused: bool = False,
        gate_fingerprints: tuple[str, ...] = (),
        **said: Any,
    ) -> tuple[str, dict[str, Any], str | None]:
        """Write the trace line and sign the evidence, which say the same: (trace id, evidence, catalog hash)."""
        cat_hash = catalog_hash(self.scoped) if self.scoped is not None else None
        both: dict[str, Any] = {
            "question": self.question,
            "principal_id": self.principal.principal_id,
            "tenant_id": self.principal.tenant_id,
            "model_id": self.model_id,
            "plan_hash": compiled.plan_hash if compiled is not None else None,
            "sql_hash": compiled.sql_hash if compiled is not None else None,
            **said,
        }
        line = make_trace(
            status=kind,
            backend=self.config.backend,
            catalog_hash_value=cat_hash,
            duration_ms=self.timer.ms(),
            refused=refused,
            **both,
        )
        write_trace(line)
        evidence = build_evidence(
            kind=kind,
            trace_id=line.trace_id,
            catalog_hash=cat_hash,
            policy_checks=SQL_PATH_CHECKS if compiled is not None else None,
            gate_fingerprints=gate_fingerprints,
            **both,
        )
        return line.trace_id, evidence, cat_hash

    def clarify(
        self,
        message: str,
        code: ClarifyCode,
        *,
        refused: bool = True,
        offered_readings: tuple[str, ...] = (),
        readings_differ_on: tuple[str, ...] = (),
    ) -> AskOutcome:
        """No answer: say why, record it, and suggest what can be asked."""
        trace_id, evidence, _ = self.record(
            "refuse",
            refused=refused,
            clarify_code=code,
            offered_readings=offered_readings,
            readings_differ_on=readings_differ_on,
        )
        return AskOutcome(
            status="clarify",
            question=self.question,
            clarify_message=message,
            clarify_code=code,
            refused=refused,
            audit={**audit_principal_fields(self.principal), "trace_id": trace_id},
            retrieved_tables=self.retrieved,
            suggestions=suggest_questions(self.question, self.scoped, code=code) if self.scoped is not None else [],
            trace_id=trace_id,
            evidence=evidence,
        )

    def audit(self, compiled: CompiledQuery, cat_hash: str | None) -> dict[str, Any]:
        return {
            **audit_principal_fields(self.principal),
            "backend": self.config.backend,
            "plan_hash": compiled.plan_hash,
            "retrieved_tables": self.retrieved,
            "catalog_hash": cat_hash,
        }


@contextmanager
def _failure_traced(
    question: str, principal: Principal, config: RuntimeConfig, model_id: str | None
) -> Iterator[None]:
    """An ask that ends because the warehouse or the model failed leaves its trace line too."""
    timer = TraceTimer()
    try:
        yield
    except (ExecutionError, PlannerError) as exc:
        code = "planner_unavailable" if isinstance(exc, PlannerError) else "execution_failed"
        write_trace(
            make_trace(
                status="error",
                question=question,
                principal_id=principal.principal_id,
                tenant_id=principal.tenant_id,
                backend=config.backend,
                clarify_code="warehouse_unavailable" if isinstance(exc, WarehouseUnavailable) else code,
                model_id=model_id,
                duration_ms=timer.ms(),
            )
        )
        raise


def ask(
    question: str,
    *,
    principal: Principal,
    config: RuntimeConfig,
    catalog: Catalog,
    client: LLMClient | None = None,
    review_only: bool = False,
    execute: bool = True,
    options: ExecuteOptions | None = None,
) -> AskOutcome:
    """Plan (and optionally execute) a question for an already-resolved principal."""
    with _failure_traced(question, principal, config, _client_model_id(client)):
        return _ask(
            question, principal=principal, config=config, catalog=catalog, client=client,
            review_only=review_only, execute=execute, options=options,
        )


def _ask(
    question: str,
    *,
    principal: Principal,
    config: RuntimeConfig,
    catalog: Catalog,
    client: LLMClient | None,
    review_only: bool,
    execute: bool,
    options: ExecuteOptions | None,
) -> AskOutcome:
    asked = _Asked((question or "").strip(), principal, config, _client_model_id(client))
    scoped = _scoped_or_refusal(asked, catalog)
    if isinstance(scoped, AskOutcome):
        return scoped
    k = retrieve_k_from_env(len(scoped.tables))
    asked.retrieved = retrieve_tables(asked.question, scoped, k=k)
    prompt_catalog, relevant = prompt_catalog_and_hint(scoped, asked.retrieved)
    if k > 0 and len(scoped.tables) > 8:
        link = link_tables(asked.question, scoped, k=k)
        if link.confidence < confidence_threshold():
            asked.retrieved = list(link.tables)
            return asked.clarify(low_confidence_message(link), "low_link_confidence")

    client = client or get_client()
    asked.model_id = _client_model_id(client)
    checker = _second_reader(client)
    options = options or ExecuteOptions(audit_path=config.audit_path)
    gate_runs: dict[str, ExecutionResult] = {}
    planned = plan_sql_question(
        asked.question,
        scoped,
        client,
        max_repairs=1,
        row_filters=principal.row_filters,
        prompt_catalog=prompt_catalog,
        relevant_tables=relevant,
        value_probe=lambda probe: execute_compiled_query(
            probe, config, principal=principal, options=_PROBE_OPTIONS
        ).rows,
        answer_probe=_answer_probe(asked, scoped, options, gate_runs),
        check_client=checker,
    )
    if planned.from_second_reading:  # the query served is the second reader's
        asked.model_id = _client_model_id(checker) or asked.model_id
    compiled = planned.compiled  # validate_sql already applied the principal's row filters
    if planned.status != "ok" or compiled is None:
        return _not_planned(asked, planned, _client_model_id(checker), gate_runs)

    explanation = _SQL_EXPLANATION
    if planned.certified_id:
        approved = next((c for c in scoped.certified if c.id == planned.certified_id), None)
        explanation = f"Certified answer {planned.certified_id}: {approved.question if approved else ''}".rstrip(": ")
    review = {"plan_hash": compiled.plan_hash, "sql": planned.source_sql}
    review["signature"] = sign_review(review, principal)
    fingerprints = planned.gate_fingerprints or ()
    if review_only or not execute:
        return _to_confirm(asked, compiled, explanation, review, fingerprints)
    return _answer(
        asked,
        scoped,
        compiled,
        explanation,
        review,
        options,
        gate_fingerprints=fingerprints,
        executed=gate_runs.get(compiled.sql_hash),
    )


def _scoped_or_refusal(asked: _Asked, catalog: Catalog) -> Catalog | AskOutcome:
    """The caller's part of the catalog, or the refusal of a question that needs no model to refuse."""
    if too_long := question_too_long(asked.question):
        return asked.clarify(too_long, "invalid_request")
    if looks_like_sql_statement(asked.question):
        wrong = "Submit a natural-language question. SQL is compiled by the server, not accepted from callers."
        return asked.clarify(wrong, "sql_in_question")
    try:
        scoped = asked.scoped = catalog_for_principal(catalog, asked.principal)
    except PermissionError as exc:
        return asked.clarify(str(exc), "auth")
    if not asked.question:
        return asked.clarify("Question is empty", "invalid_request")
    if ambiguous := ambiguous_metrics(asked.question, scoped):
        return asked.clarify(ambiguous, "ambiguous_metric")
    return scoped


def _answer_probe(
    asked: _Asked, scoped: Catalog, options: ExecuteOptions, runs: dict[str, ExecutionResult]
) -> Callable[[CompiledQuery], list[tuple[Any, ...]]]:
    """Runs a reading for the gate, and keeps the run in `runs`.

    The gate compares the answers themselves, so it reads every row an answer may hold: the first
    1,000 of a long list sorted two ways are two lists. The run it checked is the answer: _answer
    shows its first rows and does not run the query again.
    """
    every = replace(options, max_rows=max(options.max_rows, scoped.max_limit))

    def probe(reading: CompiledQuery) -> list[tuple[Any, ...]]:
        run = execute_compiled_query(
            reading, asked.config, question=asked.question, principal=asked.principal, options=every
        )
        cut = len(run.rows) > options.max_rows
        runs[reading.sql_hash] = replace(run, rows=run.rows[: options.max_rows], truncated=True) if cut else run
        return run.rows

    return probe


def _not_planned(
    asked: _Asked, planned: PlannerResult, checker_id: str | None, runs: dict[str, ExecutionResult]
) -> AskOutcome:
    """The refusal of a question the planner did not answer, with both readings when they are offered."""
    code = planned.clarify_code or ("planner_refusal" if planned.refused else "validation_failed")
    offer = _offer(planned, (asked.model_id, checker_id)) if code == "unstable_answer" and readings_offered() else []
    outcome = asked.clarify(
        planned.clarify_message or "Could not plan this question",
        code,
        refused=planned.refused,
        offered_readings=tuple(c.sql_hash for c, _, _ in offer),
        readings_differ_on=planned.readings_differ_on,
    )
    if offer and outcome.trace_id:
        outcome.readings = _readings(offer, runs, asked.principal, outcome.trace_id)
    return outcome


def execute_reviewed(
    question: str,
    *,
    principal: Principal,
    config: RuntimeConfig,
    catalog: Catalog,
    plan_hash: str,
    sql: str,
    signature: str = "",
    options: ExecuteOptions | None = None,
    chosen_from: str | None = None,
    model_id: str | None = None,
) -> AskOutcome:
    """Run the query a user reviewed via /ask/review: no LLM call.

    The reviewed SQL is re-validated against the principal's catalog and row filters,
    re-compiled, and must hash to `plan_hash`. Raises
    ReviewMismatch otherwise, so a re-plan can never run in place of the review.
    Raises ReviewForbidden unless `signature` is the one this server issued.
    `chosen_from` and `model_id` come with a reading offered when two readings disagreed:
    signed with it, so the answer is recorded as the person's choice of that model's query.
    """
    review: dict[str, Any] = {"plan_hash": plan_hash, "sql": sql}
    if chosen_from is not None or model_id is not None:
        review.update(chosen_from=chosen_from, model_id=model_id)
    verify_review(review, principal, signature)
    review["signature"] = signature
    asked = _Asked(question, principal, config, model_id)
    try:
        scoped = asked.scoped = catalog_for_principal(catalog, principal)
    except PermissionError as exc:
        return asked.clarify(str(exc), "auth")
    try:
        compiled = validate_sql(sql, scoped, row_filters=principal.row_filters).compiled
    except SqlValidationFailed as exc:
        raise ReviewMismatch(f"reviewed query no longer validates: {exc}") from exc
    if compiled.plan_hash != plan_hash:
        raise ReviewMismatch("reviewed query no longer matches plan_hash")
    explanation = _CHOSEN_EXPLANATION if chosen_from else _SQL_EXPLANATION
    options = options or ExecuteOptions(audit_path=config.audit_path)
    with _failure_traced(question, principal, config, model_id):
        return _answer(asked, scoped, compiled, explanation, review, options, chosen_from=chosen_from)


def _to_confirm(
    asked: _Asked, compiled: CompiledQuery, explanation: str, review: dict[str, Any], gate_fingerprints: tuple[str, ...]
) -> AskOutcome:
    """The query for the person to look at first. Nothing was answered."""
    trace_id, evidence, cat_hash = asked.record("confirm", compiled=compiled, gate_fingerprints=gate_fingerprints)
    return AskOutcome(
        status="confirm",
        question=asked.question,
        explanation=explanation,
        sql=compiled.sql,
        audit={**asked.audit(compiled, cat_hash), "trace_id": trace_id},
        retrieved_tables=asked.retrieved,
        compiled=compiled,
        review=review,
        trace_id=trace_id,
        evidence=evidence,
    )


def _answer(
    asked: _Asked,
    scoped: Catalog,
    compiled: CompiledQuery,
    explanation: str,
    review: dict[str, Any],
    options: ExecuteOptions,
    *,
    gate_fingerprints: tuple[str, ...] = (),
    executed: ExecutionResult | None = None,
    chosen_from: str | None = None,
) -> AskOutcome:
    """Run the query and say what it returned.

    `executed` is the run of `compiled` the gate already checked; the answer is that run.
    `chosen_from` is the refusal whose readings offered the query the person chose.
    """

    def run(query: CompiledQuery, opts: ExecuteOptions) -> ExecutionResult:
        return execute_compiled_query(
            query, asked.config, question=asked.question, principal=asked.principal, options=opts
        )

    result = executed if executed is not None else run(compiled, options)
    ahead = replace(options, max_rows=len(result.rows) + TIE_LOOKAHEAD)
    try:  # one more statement, only for an answer that sorts and fills its own LIMIT
        tied = tied_past_limit(compiled, scoped.sql_dialect, len(result.rows), lambda check: run(check, ahead).rows)
    except ExecutionError:  # a check that cannot run says nothing; the answer stands
        tied = 0
    rows = [[format_result_value(c) for c in row] for row in result.rows]
    units = result_column_units(result.columns, catalog=scoped, compiled=compiled)
    fingerprint = result_fingerprint(result.rows, list(result.columns))
    trace_id, evidence, cat_hash = asked.record(
        "ok",
        compiled=compiled,
        gate_fingerprints=gate_fingerprints,
        result_fingerprint=fingerprint,
        chosen_from=chosen_from,
        tied_past_limit=tied,
    )
    return AskOutcome(
        status="ok",
        question=asked.question,
        explanation=explanation,
        sql=compiled.sql,
        answer=format_template_answer(
            asked.question, result, catalog=scoped, compiled=compiled, tied_past_limit=tied
        ),
        audit={
            **asked.audit(compiled, cat_hash),
            "sql_hash": compiled.sql_hash,
            "row_count": len(result.rows),
            "trace_id": trace_id,
            "result_fingerprint": fingerprint,
        },
        columns=list(result.columns),
        rows=rows,
        retrieved_tables=asked.retrieved,
        column_units=units,
        scale_note=money_scale_note(result.columns, rows, units),
        compiled=compiled,
        review=review,
        trace_id=trace_id,
        evidence=evidence,
    )


def _second_reader(client: LLMClient) -> LLMClient | None:
    """The client that reads the question a second time for the self-consistency gate.

    A real model client supplies its own sampling twin. A client without one (a scripted
    test client) runs without the gate.
    """
    twin = getattr(client, "check_twin", None)
    return twin() if callable(twin) else None


def production_auth_blocked() -> str | None:
    """Dev identity is forbidden when SECURE_QUERY_ENV=production."""
    mode = setting("SECURE_QUERY_AUTH_MODE").lower()
    if is_production() and mode == "dev":
        return "SECURE_QUERY_AUTH_MODE=dev is not allowed when SECURE_QUERY_ENV=production"
    return None
