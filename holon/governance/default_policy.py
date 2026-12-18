"""The fleet's current discipline, encoded as a `Policy` (GOVERNANCE-001).

- P0 决策请求/异常 → immediate, SLA 30 min, escalate directly to principal.
- P1 例行状态 → digest, SLA 24 h.
- P2 回执/归档 → archive; receipts required, overdue 48 h → 翻案 marker.
- P3 → archive (lowest grade; SLA 168 h = weekly sweep).
- Tier0 none / Tier1 single / Tier2 quorum(3); irreversible infrastructure
  operations route to Tier2 (quorum of 3).
"""
from __future__ import annotations

from .schema import Approval, ClassPolicy, Policy, ReceiptDiscipline, Route, TierPolicy


def default_policy() -> Policy:
    """Return the fleet default policy (fresh instance each call — safe to mutate)."""
    policy = Policy(
        classes={
            "P0": ClassPolicy(Route.IMMEDIATE, 0.5, ["principal"]),
            "P1": ClassPolicy(Route.DIGEST, 24.0),
            "P2": ClassPolicy(Route.ARCHIVE, 72.0),
            "P3": ClassPolicy(Route.ARCHIVE, 168.0),
        },
        tiers={
            "Tier0": TierPolicy(Approval.NONE),
            "Tier1": TierPolicy(Approval.SINGLE),
            "Tier2": TierPolicy(Approval.QUORUM, quorum_size=3),
        },
        receipt=ReceiptDiscipline(required=True, overdue_hours=48.0),
        irreversible_tier="Tier2",
    )
    policy.validate()
    return policy
