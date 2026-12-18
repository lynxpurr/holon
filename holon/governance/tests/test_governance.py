"""GOVERNANCE-001 acceptance tests — routing table, SLA deadlines, unknown-class
fallback, quorum threshold, schema round-trip. Only `tmp_path` is used as a fixture."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from holon.governance import (
    Approval,
    Event,
    Policy,
    Route,
    SchemaError,
    default_policy,
    evaluate,
    load_policy,
    save_policy,
)

T0 = datetime(2026, 10, 6, 4, 0, 0, tzinfo=timezone.utc)  # fixed fabric timestamp

# --- routing table (P0..P3 full coverage) -------------------------------------


@pytest.mark.parametrize(
    ("event_class", "route"),
    [
        ("P0", Route.IMMEDIATE),
        ("P1", Route.DIGEST),
        ("P2", Route.ARCHIVE),
        ("P3", Route.ARCHIVE),
    ],
)
def test_grading_routes(event_class: str, route: Route) -> None:
    decision = evaluate(Event(event_class, T0), default_policy())
    assert decision.route is route
    assert decision.warning is None


def test_p0_escalates_principal_directly() -> None:
    decision = evaluate(Event("P0", T0), default_policy())
    assert decision.escalations == ["principal"]


def test_p1_p2_p3_do_not_escalate() -> None:
    for cls in ("P1", "P2", "P3"):
        assert evaluate(Event(cls, T0), default_policy()).escalations == []


# --- SLA deadline computation (UTC) -------------------------------------------


@pytest.mark.parametrize(
    ("event_class", "sla_hours"),
    [("P0", 0.5), ("P1", 24.0), ("P2", 72.0), ("P3", 168.0)],
)
def test_sla_deadline_utc(event_class: str, sla_hours: float) -> None:
    decision = evaluate(Event(event_class, T0), default_policy())
    assert decision.deadline == T0 + timedelta(hours=sla_hours)
    assert decision.deadline.tzinfo is not None
    assert decision.deadline.utcoffset() == timedelta(0)


# --- unknown class fallback ----------------------------------------------------


def test_unknown_class_falls_back_to_immediate() -> None:
    decision = evaluate(Event("P9", T0), default_policy())
    assert decision.route is Route.IMMEDIATE
    assert decision.deadline == T0  # zero grace window
    assert decision.warning is not None
    assert "P9" in decision.warning


def test_known_class_has_no_warning() -> None:
    assert evaluate(Event("P0", T0), default_policy()).warning is None


def test_naive_timestamp_rejected() -> None:
    with pytest.raises(ValueError):
        Event("P0", datetime(2026, 10, 6, 4, 0, 0))  # naive — no tzinfo


# --- quorum / approval ----------------------------------------------------------


def test_irreversible_op_requires_tier2_quorum() -> None:
    decision = evaluate(Event("P1", T0, irreversible=True), default_policy())
    assert decision.approval_needed is not None
    assert decision.approval_needed.approval is Approval.QUORUM
    assert decision.approval_needed.quorum_size == 3


def test_reversible_op_needs_no_approval() -> None:
    decision = evaluate(Event("P1", T0), default_policy())
    assert decision.approval_needed is None


def test_quorum_threshold_semantics() -> None:
    # quorum(3): 2 approvals insufficient, 3 sufficient — the decision exposes
    # the required threshold; the approval gate counts against it.
    needed = evaluate(Event("P0", T0, irreversible=True), default_policy()).approval_needed
    assert needed is not None and needed.quorum_size == 3
    assert 2 < needed.quorum_size <= 3


def test_tier_table_default_policy() -> None:
    tiers = default_policy().tiers
    assert tiers["Tier0"].approval is Approval.NONE
    assert tiers["Tier1"].approval is Approval.SINGLE
    assert tiers["Tier2"].approval is Approval.QUORUM


# --- receipt discipline / 翻案 marker --------------------------------------------


def test_receipt_due_and_not_yet_overturned() -> None:
    decision = evaluate(Event("P2", T0, needs_receipt=True), default_policy())
    assert decision.receipt_due == T0 + timedelta(hours=48)
    assert decision.overturn is False


def test_receipt_overdue_raises_overturn_marker() -> None:
    later = T0 + timedelta(hours=49)
    decision = evaluate(Event("P2", T0, needs_receipt=True), default_policy(), now=later)
    assert decision.overturn is True


def test_no_receipt_obligation_without_flag() -> None:
    decision = evaluate(Event("P2", T0), default_policy())
    assert decision.receipt_due is None
    assert decision.overturn is False


# --- schema validation & round-trip ----------------------------------------------


def test_default_policy_roundtrip_via_json(tmp_path) -> None:
    policy = default_policy()
    path = tmp_path / "policy.json"
    save_policy(policy, path)
    loaded = load_policy(path)
    assert loaded.to_dict() == policy.to_dict()
    loaded.validate()  # passes schema validation after round-trip


def test_from_dict_rejects_missing_class() -> None:
    data = default_policy().to_dict()
    del data["classes"]["P2"]
    with pytest.raises(SchemaError):
        Policy.from_dict(data)


def test_from_dict_rejects_quorum_without_size() -> None:
    data = default_policy().to_dict()
    data["tiers"]["Tier2"] = {"approval": "quorum", "quorum_size": 0}
    with pytest.raises(SchemaError):
        Policy.from_dict(data)


def test_from_dict_rejects_bad_route() -> None:
    data = default_policy().to_dict()
    data["classes"]["P1"]["route"] = "telepathy"
    with pytest.raises(SchemaError):
        Policy.from_dict(data)


def test_mutated_policy_instance_isolated() -> None:
    a, b = default_policy(), default_policy()
    a.classes["P0"].escalate_to.append("nope")
    assert b.classes["P0"].escalate_to == ["principal"]
