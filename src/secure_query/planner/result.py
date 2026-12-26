"""What the SQL planner returns."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from secure_query.kernel.compile import CompiledQuery
from secure_query.kernel.logical_plan import LogicalPlan
from secure_query.kernel.metrics import MetricSpec
from secure_query.planner.clarify import ClarifyCode


@dataclass
class PlannerResult:
    """Outcome of plan_sql_question."""

    status: Literal["ok", "clarify"]
    question: str
    plan: LogicalPlan | None = None
    compiled: CompiledQuery | None = None
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    clarify_message: str | None = None
    raw_responses: list[str] = field(default_factory=list)
    refused: bool = False
    """True when the model deliberately declined, vs. failing to produce a valid query."""
    clarify_code: ClarifyCode | None = None
    metric: MetricSpec | None = None
    refused_by_model: bool = False
    """The model declined. clarify_code is inferred from its wording (for the UI),
    so it must not be credited to a deterministic guard in eval scorecards."""
    source_sql: str | None = None
    """The model's SQL that validated (re-validated by /ask/execute); on an `unstable_answer`
    refusal, the first reading's."""
    second_source_sql: str | None = None
    """On an `unstable_answer` refusal, the second reading's SQL, so the person can run either."""
    blocked: CompiledQuery | None = None
    """A valid query a guard refused. Never executed by the product; the eval harness
    runs it to score whether the guard blocked a right or wrong answer."""
    readings_differ_on: tuple[str, ...] = ()
    """On an `unstable_answer` refusal, the kinds of difference its message names (unmatched_rows,
    filter, columns, ...); empty when none could be named."""
    second_blocked: CompiledQuery | None = None
    """On an `unstable_answer` refusal, the second reading's query (None when it had none),
    scored by the eval harness the same way: was either reading right?"""
    gate_fingerprints: tuple[str, ...] = ()
    """Execution fingerprints from the self-consistency gate."""
    certified_id: str | None = None
    """The analyst-approved answer the question was routed to, if any."""
    from_second_reading: bool = False
    """The query served is the second reading's: it shows what the first does and more, so
    the trace names the second reader's model."""
