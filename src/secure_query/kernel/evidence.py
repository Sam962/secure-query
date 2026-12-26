"""Signed Evidence Bundle — why an answer (or refusal) was allowed.

Signed with Ed25519 when SECURE_QUERY_EVIDENCE_PRIVATE_KEY is set, so an auditor can verify
a bundle with the public key alone; otherwise with the review HMAC secret. Question text is
never included — only its hash.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from secure_query.kernel.signing import evidence_matches, sign_evidence

EvidenceKind = Literal["ok", "confirm", "refuse"]


@dataclass(frozen=True)
class EvidenceBundle:
    """Verifiable record of what the kernel decided."""

    version: str
    kind: EvidenceKind
    trace_id: str
    timestamp: str
    principal_id: str | None
    tenant_id: str | None
    question_sha256: str
    catalog_hash: str | None
    model_id: str | None
    plan_hash: str | None
    sql_hash: str | None
    result_fingerprint: str | None
    clarify_code: str | None
    policy_checks: tuple[str, ...]
    gate_fingerprints: tuple[str, ...] = ()
    chosen_from: str | None = None
    """The refusal (trace id) whose disagreeing readings offered this query: the person chose it."""
    offered_readings: tuple[str, ...] = ()
    """On a refusal that showed the disagreeing readings: each one's sql_hash."""
    tied_past_limit: int = 0
    """Rows the answer's own LIMIT left out that rank the same as its last row (the answer says so)."""
    readings_differ_on: tuple[str, ...] = ()
    """On a refusal whose two readings disagreed: the kinds of difference its message names."""
    signature: str = ""

    def payload_for_sign(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("signature", None)
        # Signed only when set, so earlier bundles still verify.
        if data["chosen_from"] is None:
            data.pop("chosen_from")
        if not data["offered_readings"]:
            data.pop("offered_readings")
        if not data["tied_past_limit"]:
            data.pop("tied_past_limit")
        if not data["readings_differ_on"]:
            data.pop("readings_differ_on")
        return data

    def sign(self) -> EvidenceBundle:
        body = json.dumps(self.payload_for_sign(), sort_keys=True, separators=(",", ":"), default=str)
        return EvidenceBundle(**{**asdict(self), "signature": sign_evidence(body)})

    def verify(self, public_key_pem: str | None = None) -> bool:
        """With `public_key_pem`, anyone can verify an Ed25519-signed bundle without the server."""
        if not self.signature:
            return False
        body = json.dumps(self.payload_for_sign(), sort_keys=True, separators=(",", ":"), default=str)
        return evidence_matches(body, self.signature, public_key_pem)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# The checks each path runs. A bundle lists only the checks of the path that produced the query.
SQL_PATH_CHECKS = (
    "allowlist_columns",
    "no_pii_high",
    "approved_joins",
    "fan_out",
    "owner_rules",
    "row_filters",
    "read_only",
    "limit_capped",
)


def build_evidence(
    *,
    kind: EvidenceKind,
    trace_id: str,
    question: str,
    principal_id: str | None = None,
    tenant_id: str | None = None,
    catalog_hash: str | None = None,
    model_id: str | None = None,
    plan_hash: str | None = None,
    sql_hash: str | None = None,
    result_fingerprint: str | None = None,
    clarify_code: str | None = None,
    policy_checks: tuple[str, ...] | None = None,
    gate_fingerprints: tuple[str, ...] = (),
    chosen_from: str | None = None,
    offered_readings: tuple[str, ...] = (),
    tied_past_limit: int = 0,
    readings_differ_on: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Return a signed evidence dict ready for AskOutcome / API responses.

    `policy_checks` is required for kinds "ok" and "confirm": the caller names the
    checks of the path that produced the query.
    """
    if policy_checks is None:
        if kind != "refuse":
            raise ValueError(f"build_evidence(kind={kind!r}) requires policy_checks")
        policy_checks = ("refused",)
    checks = policy_checks
    q_hash = hashlib.sha256((question or "").encode()).hexdigest()
    bundle = EvidenceBundle(
        version="evidence/1",
        kind=kind,
        trace_id=trace_id,
        timestamp=datetime.now(timezone.utc).isoformat(),
        principal_id=principal_id,
        tenant_id=tenant_id,
        question_sha256=q_hash,
        catalog_hash=catalog_hash,
        model_id=model_id,
        plan_hash=plan_hash,
        sql_hash=sql_hash,
        result_fingerprint=result_fingerprint,
        clarify_code=clarify_code,
        policy_checks=checks,
        gate_fingerprints=gate_fingerprints,
        chosen_from=chosen_from,
        offered_readings=tuple(offered_readings),
        tied_past_limit=tied_past_limit,
        readings_differ_on=tuple(readings_differ_on),
    ).sign()
    return bundle.to_dict()
