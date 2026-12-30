"""Signed Evidence Bundle round-trip and ask() wiring."""

from __future__ import annotations

import pytest

from secure_query.api.service import ask
from secure_query.auth import Principal
from secure_query.demo.chinook import sample_catalog
from secure_query.engine.runtime import runtime_config
from secure_query.kernel.evidence import (
    SQL_PATH_CHECKS,
    EvidenceBundle,
    build_evidence,
)
from secure_query.planner import MockLLMClient
from secure_query.planner.confidence import link_tables


def test_evidence_signs_and_verifies() -> None:
    raw = build_evidence(
        kind="ok",
        trace_id="abc",
        question="revenue by country",
        principal_id="demo-user",
        tenant_id="chinook",
        catalog_hash="deadbeef",
        plan_hash="sql:1234",
        sql_hash="abcd",
        result_fingerprint="fp1",
        policy_checks=SQL_PATH_CHECKS,
    )
    assert raw["signature"]
    bundle = EvidenceBundle(**{**raw, "policy_checks": tuple(raw["policy_checks"]), "gate_fingerprints": tuple(raw.get("gate_fingerprints") or ())})
    assert bundle.verify()
    tampered = EvidenceBundle(**{**raw, "policy_checks": ("tampered",), "gate_fingerprints": (), "signature": raw["signature"]})
    assert not tampered.verify()


def test_a_pick_is_signed_and_earlier_bundles_still_verify() -> None:
    """chosen_from is signed when set (PLAN 14.2); a bundle signed before it existed still verifies."""
    fields = dict(kind="ok", trace_id="t2", question="q", plan_hash="sql:1", policy_checks=SQL_PATH_CHECKS)
    raw = build_evidence(**fields, chosen_from="t1")
    as_bundle = {**raw, "policy_checks": tuple(raw["policy_checks"]), "gate_fingerprints": ()}
    assert EvidenceBundle(**as_bundle).verify()
    assert not EvidenceBundle(**{**as_bundle, "chosen_from": "t0"}).verify()
    assert not EvidenceBundle(**{**as_bundle, "chosen_from": None}).verify()
    earlier = {k: v for k, v in build_evidence(**fields).items() if k != "chosen_from"}
    assert EvidenceBundle(**{**earlier, "policy_checks": SQL_PATH_CHECKS, "gate_fingerprints": ()}).verify()



def test_offered_readings_are_signed_and_earlier_bundles_still_verify() -> None:
    """A refusal that showed the disagreeing readings signs their sql hashes (PLAN 14.4); a bundle
    signed before the field existed still verifies."""
    fields = dict(kind="refuse", trace_id="t3", question="q", clarify_code="unstable_answer")
    raw = build_evidence(**fields, offered_readings=("h1", "h2"))
    as_bundle = {**raw, "policy_checks": tuple(raw["policy_checks"]), "gate_fingerprints": ()}
    assert EvidenceBundle(**as_bundle).verify()
    assert not EvidenceBundle(**{**as_bundle, "offered_readings": ("h1",)}).verify()
    assert not EvidenceBundle(**{**as_bundle, "offered_readings": ()}).verify()
    earlier = {k: v for k, v in build_evidence(**fields).items() if k not in ("chosen_from", "offered_readings")}
    assert EvidenceBundle(**{**earlier, "policy_checks": tuple(earlier["policy_checks"]), "gate_fingerprints": ()}).verify()

def test_tied_past_limit_is_signed_and_earlier_bundles_still_verify() -> None:
    """An answer whose LIMIT cut through a tie signs the count (PLAN 16.1); a bundle signed before
    the field existed still verifies."""
    fields = dict(kind="ok", trace_id="t4", question="q", policy_checks=("sql",))
    raw = build_evidence(**fields, tied_past_limit=11)
    as_bundle = {**raw, "policy_checks": tuple(raw["policy_checks"]), "gate_fingerprints": (), "offered_readings": ()}
    assert EvidenceBundle(**as_bundle).verify()
    assert not EvidenceBundle(**{**as_bundle, "tied_past_limit": 0}).verify()
    earlier = {k: v for k, v in build_evidence(**fields).items() if k != "tied_past_limit"}
    assert EvidenceBundle(**{**earlier, "policy_checks": ("sql",), "gate_fingerprints": (), "offered_readings": ()}).verify()


def test_what_the_readings_differ_on_is_signed_and_earlier_bundles_still_verify() -> None:
    """A refusal that names what its two readings disagree on signs the kinds (PLAN 17.2); a bundle
    signed before the field existed still verifies."""
    fields = dict(kind="refuse", trace_id="t5", question="q", clarify_code="unstable_answer")
    raw = build_evidence(**fields, readings_differ_on=("filter", "columns"))
    lists = {"policy_checks": ("refused",), "gate_fingerprints": (), "offered_readings": ()}
    assert EvidenceBundle(**{**raw, **lists}).verify()
    assert not EvidenceBundle(**{**raw, **lists, "readings_differ_on": ("filter",)}).verify()
    earlier = {k: v for k, v in build_evidence(**fields).items() if k != "readings_differ_on"}
    assert EvidenceBundle(**{**earlier, **lists}).verify()


def test_ask_refuse_includes_evidence(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    outcome = ask(
        "SELECT email FROM Customer",
        principal=Principal(principal_id="demo-user", tenant_id="chinook"),
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient(),
    )
    assert outcome.status == "clarify"
    assert outcome.evidence is not None
    assert outcome.evidence["kind"] == "refuse"
    assert outcome.evidence["signature"]


def test_review_evidence_lists_the_checks_that_ran(monkeypatch, tmp_path) -> None:
    import json

    import pytest

    monkeypatch.setenv("SECURE_QUERY_TRACE_PATH", str(tmp_path / "trace.jsonl"))
    who = Principal(principal_id="demo-user", tenant_id="chinook")

    sql_path = ask(
        "How many invoices are there?",
        principal=who,
        config=runtime_config(),
        catalog=sample_catalog(),
        client=MockLLMClient([json.dumps({"sql": "SELECT COUNT(*) FROM Invoice"})]),
        review_only=True,
    )
    assert sql_path.status == "confirm" and sql_path.evidence["kind"] == "confirm"
    assert tuple(sql_path.evidence["policy_checks"]) == SQL_PATH_CHECKS

    with pytest.raises(ValueError, match="policy_checks"):
        build_evidence(kind="ok", trace_id="t", question="q")


def test_link_tables_returns_confidence() -> None:
    decision = link_tables("revenue by country", sample_catalog(), k=4)
    assert decision.choice
    assert 0.0 <= decision.confidence <= 1.0
    assert decision.alternatives


def test_evidence_signed_with_ed25519_verifies_with_the_public_key_alone(monkeypatch) -> None:
    import pytest

    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    from secure_query.kernel.evidence import EvidenceBundle, build_evidence
    from secure_query.kernel.signing import evidence_public_key

    pem = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    monkeypatch.setenv("SECURE_QUERY_EVIDENCE_PRIVATE_KEY", pem)
    raw = build_evidence(kind="refuse", trace_id="t1", question="q")
    public = evidence_public_key()
    assert raw["signature"].startswith(f"ed25519:{public['key_id']}:")

    monkeypatch.delenv("SECURE_QUERY_EVIDENCE_PRIVATE_KEY")  # the auditor has no private key
    as_bundle = {**raw, "policy_checks": tuple(raw["policy_checks"]), "gate_fingerprints": tuple(raw["gate_fingerprints"])}
    assert EvidenceBundle(**as_bundle).verify(public["public_key_pem"])
    assert not EvidenceBundle(**{**as_bundle, "clarify_code": "tampered"}).verify(public["public_key_pem"])
    other = Ed25519PrivateKey.generate().public_key()
    from cryptography.hazmat.primitives.serialization import PublicFormat

    other_pem = other.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    assert not EvidenceBundle(**as_bundle).verify(other_pem)


def test_another_kind_of_key_verifies_no_evidence() -> None:
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from secure_query.kernel.signing import evidence_matches

    pem = generate_private_key(SECP256R1()).public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    assert not evidence_matches("m", "ed25519:k:AAAA", pem.decode())
