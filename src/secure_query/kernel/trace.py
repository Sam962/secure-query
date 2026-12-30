"""Request-level trace: every ask / confirm / refuse / execute writes one record.

Unlike execute AuditRecord (which only fires when SQL runs), TraceRecord covers
refusals and reviews (/ask/review) so a security review can reconstruct who asked
what was refused and why.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from secure_query.kernel import ledger
from secure_query.kernel.catalog import Catalog
from secure_query.settings import audit_path, setting

TraceStatus = Literal["ok", "confirm", "refuse", "error"]


@dataclass(frozen=True)
class TraceRecord:
    """One ask lifecycle event. Question text is never stored — only its hash."""

    trace_id: str
    timestamp: str
    status: TraceStatus
    principal_id: str | None
    tenant_id: str | None
    backend: str | None
    question_sha256: str
    question_length: int
    clarify_code: str | None
    model_id: str | None
    catalog_hash: str | None
    plan_hash: str | None
    sql_hash: str | None
    result_fingerprint: str | None
    duration_ms: float
    refused: bool = False
    chosen_from: str | None = None
    """The refusal whose disagreeing readings offered this query: the person chose it."""
    offered_readings: tuple[str, ...] = ()
    """On a refusal that showed the disagreeing readings (their SQL and first rows): each one's
    sql_hash, which the audit rows of the gate's runs carry."""
    tied_past_limit: int = 0
    """Rows the answer's own LIMIT left out that rank the same as its last row (the answer says
    so); counted exactly up to TIE_LOOKAHEAD."""
    readings_differ_on: tuple[str, ...] = ()
    """On a refusal whose two readings disagreed: the kinds of difference its message names
    (unmatched_rows, filter, columns, ...). Never the words, which can quote the question."""

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


def catalog_hash(catalog: Catalog) -> str:
    """Stable short hash of the approved allowlist the principal saw."""
    payload = catalog.model_dump_json()
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def question_digest(question: str) -> tuple[str, int]:
    raw = question or ""
    return hashlib.sha256(raw.encode()).hexdigest(), len(raw)


def default_trace_path() -> Path | None:
    """SECURE_QUERY_TRACE_PATH, else same directory as the audit log, else None."""
    explicit = setting("SECURE_QUERY_TRACE_PATH")
    if explicit:
        return Path(explicit)
    audit = audit_path()
    if not audit:
        return None
    return Path(audit).with_name("trace.jsonl")


def write_trace(record: TraceRecord, path: Path | None = None) -> None:
    target = path if path is not None else default_trace_path()
    if target is None:
        return
    ledger.append(target, record.to_json())


def make_trace(
    *,
    status: TraceStatus,
    question: str,
    principal_id: str | None = None,
    tenant_id: str | None = None,
    backend: str | None = None,
    clarify_code: str | None = None,
    model_id: str | None = None,
    catalog_hash_value: str | None = None,
    plan_hash: str | None = None,
    sql_hash: str | None = None,
    result_fingerprint: str | None = None,
    duration_ms: float = 0.0,
    refused: bool = False,
    trace_id: str | None = None,
    chosen_from: str | None = None,
    offered_readings: tuple[str, ...] = (),
    tied_past_limit: int = 0,
    readings_differ_on: tuple[str, ...] = (),
) -> TraceRecord:
    q_hash, q_len = question_digest(question)
    return TraceRecord(
        trace_id=trace_id or uuid.uuid4().hex,
        timestamp=datetime.now(timezone.utc).isoformat(),
        status=status,
        principal_id=principal_id,
        tenant_id=tenant_id,
        backend=backend,
        question_sha256=q_hash,
        question_length=q_len,
        clarify_code=clarify_code,
        model_id=model_id,
        catalog_hash=catalog_hash_value,
        plan_hash=plan_hash,
        sql_hash=sql_hash,
        result_fingerprint=result_fingerprint,
        duration_ms=round(duration_ms, 3),
        refused=refused,
        chosen_from=chosen_from,
        offered_readings=offered_readings,
        tied_past_limit=tied_past_limit,
        readings_differ_on=readings_differ_on,
    )


class TraceTimer:
    """Simple wall-clock helper for ask()."""

    def __init__(self) -> None:
        self._started = time.perf_counter()

    def ms(self) -> float:
        return (time.perf_counter() - self._started) * 1000


def comparable(value: Any) -> str:
    """A value as answers are compared: a number to the fourth decimal, a small one (a rate) to three digits."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return str(value)
    number = float(value)
    if 1e-9 < abs(number) < 0.1:
        number = float(f"{number:.3g}")
        if abs(number) < 0.1:
            return f"{number:.3g}"
    return f"{number:.4f}".replace("-0.0000", "0.0000")


_MOST_ORDERS = 120


def _canonical_rows(rows: Sequence[Sequence[Any]]) -> str:
    """Rows as text, ignoring the order of the rows and of the columns. A column moves as a whole:
    (5, 3) and (3, 5) in one row of two answers are the same only if every other row agrees."""
    cells = [tuple(comparable(v) for v in row) for row in rows]
    columns = sorted((sorted(column), i) for i, column in enumerate(zip(*cells)))
    alike = [[i for _, i in same] for _, same in itertools.groupby(columns, key=lambda c: c[0])]
    # Columns that hold the same values in other rows have no order of their own: take the first in text.
    orders = itertools.islice(itertools.product(*(itertools.permutations(same) for same in alike)), _MOST_ORDERS)
    found = (sorted("|".join(row[i] for same in order for i in same) for row in cells) for order in orders)
    return "\n".join(min(found, default=[]))


def answer_fingerprint(rows: Sequence[Sequence[Any]]) -> str:
    """Order-insensitive hash of an answer: two queries agree when their fingerprints match."""
    return hashlib.sha256(_canonical_rows(rows).encode()).hexdigest()[:16]


def result_fingerprint(rows: Sequence[Sequence[Any]], columns: list[str] | None = None) -> str:
    """answer_fingerprint plus the column names, for trace and evidence records."""
    body = _canonical_rows(rows)
    if columns:
        body = ",".join(columns) + "\n" + body
    return hashlib.sha256(body.encode()).hexdigest()[:16]
