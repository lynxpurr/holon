"""Policy evaluator — pure, deterministic `evaluate(event, policy) -> Decision` (GOVERNANCE-001).

Determinism contract: the decision is a function of (event, policy, now) only.
`now` defaults to `event.occurred_at`; pass it explicitly to evaluate receipt
overdue status at a later wall-clock instant. All timestamps are tz-aware UTC.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .schema import Approval, Policy, Route, TierPolicy

UNKNOWN_SLA_HOURS = 0.0  # unknown class: act immediately, no grace window


@dataclass
class Event:
    """Governance event under evaluation.

    `event_class` — priority class id ("P0".."P3"); anything else is unknown.
    `occurred_at` — tz-aware UTC timestamp the event entered the fabric.
    `irreversible` — True for irreversible infrastructure operations.
    `needs_receipt` — True if the event obliges a receipt under receipt discipline.
    """

    event_class: str
    occurred_at: datetime
    irreversible: bool = False
    needs_receipt: bool = False

    def __post_init__(self) -> None:
        if self.occurred_at.tzinfo is None:
            raise ValueError("occurred_at must be tz-aware UTC")


@dataclass
class Decision:
    """Evaluation outcome.

    `route` / `deadline` — graded route and its SLA deadline (tz-aware UTC).
    `escalations` — who gets escalated if the deadline slips.
    `approval_needed` — tier policy to satisfy (None = no approval required).
    `warning` — non-fatal anomaly (e.g. unknown class); None when clean.
    `receipt_due` — receipt deadline when receipt discipline applies.
    `overturn` — 翻案标记: receipt is (or would be) past `receipt.overdue_hours`.
    """

    route: Route
    deadline: datetime
    escalations: list[str]
    approval_needed: TierPolicy | None
    warning: str | None = None
    receipt_due: datetime | None = None
    overturn: bool = False


def evaluate(event: Event, policy: Policy, *, now: datetime | None = None) -> Decision:
    """Grade one event against a policy. Pure and deterministic — see module docstring."""
    ref = now if now is not None else event.occurred_at
    if ref.tzinfo is None:
        raise ValueError("now must be tz-aware UTC")

    class_policy = policy.classes.get(event.event_class)
    if class_policy is None:
        # Unknown class → most conservative route, escalate to everyone, warn loudly.
        route, sla_hours, warning = Route.IMMEDIATE, UNKNOWN_SLA_HOURS, (
            f"unknown event class {event.event_class!r}; "
            "falling back to immediate routing with zero SLA"
        )
        escalations = [name for cp in policy.classes.values() for name in cp.escalate_to]
    else:
        route, sla_hours, warning = class_policy.route, class_policy.sla_hours, None
        escalations = list(class_policy.escalate_to)
    deadline = event.occurred_at + timedelta(hours=sla_hours)

    approval_needed: TierPolicy | None = None
    if event.irreversible:
        tier = policy.tiers[policy.irreversible_tier]
        if tier.approval is not Approval.NONE:
            approval_needed = tier

    receipt_due: datetime | None = None
    overturn = False
    if event.needs_receipt and policy.receipt.required:
        receipt_due = event.occurred_at + timedelta(hours=policy.receipt.overdue_hours)
        overturn = ref > receipt_due

    return Decision(
        route=route,
        deadline=deadline,
        escalations=escalations,
        approval_needed=approval_needed,
        warning=warning,
        receipt_due=receipt_due,
        overturn=overturn,
    )
