"""Policy schema — P0-P3 classes, Tier 0/1/2 approval, receipt discipline (GOVERNANCE-001).

v0.1 policy files are **JSON** (`load_policy` / `save_policy`). `pyyaml` is not in
`pyproject.toml` dependencies as of v0.1 (zero-new-dependency constraint), so YAML is
not an option yet. Upgrade path: once `pyyaml` lands in `[project.dependencies]`,
switch the loader/dumper here to `yaml.safe_load`/`yaml.safe_dump` and rename the
file extension — the `to_dict`/`from_dict` model layer is format-agnostic and needs
no change.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

CLASS_IDS = ("P0", "P1", "P2", "P3")
TIER_IDS = ("Tier0", "Tier1", "Tier2")


class Route(str, Enum):
    """Grading route for the human coupler (architecture §5)."""

    IMMEDIATE = "immediate"
    DIGEST = "digest"
    ARCHIVE = "archive"


class Approval(str, Enum):
    """Approval requirement attached to a tier grant."""

    NONE = "none"
    SINGLE = "single"
    QUORUM = "quorum"


class SchemaError(ValueError):
    """Raised when a policy dict/file fails validation."""


@dataclass
class ClassPolicy:
    """Routing + SLA discipline for one priority class (P0..P3)."""

    route: Route
    sla_hours: float
    escalate_to: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route.value,
            "sla_hours": self.sla_hours,
            "escalate_to": list(self.escalate_to),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClassPolicy":
        try:
            return cls(
                route=Route(data["route"]),
                sla_hours=float(data["sla_hours"]),
                escalate_to=list(data.get("escalate_to", [])),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SchemaError(f"invalid class policy: {data!r} ({exc})") from exc


@dataclass
class TierPolicy:
    """Approval discipline for one tier (Tier0..Tier2).

    `quorum_size` is meaningful only when `approval is Approval.QUORUM`.
    """

    approval: Approval
    quorum_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"approval": self.approval.value, "quorum_size": self.quorum_size}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TierPolicy":
        try:
            return cls(
                approval=Approval(data["approval"]),
                quorum_size=int(data.get("quorum_size", 0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SchemaError(f"invalid tier policy: {data!r} ({exc})") from exc


@dataclass
class ReceiptDiscipline:
    """Receipt (回执) discipline, fleet-wide.

    `required` — events carrying the receipt flag must produce a receipt.
    `overdue_hours` — a receipt past this age carries the 翻案 (overturn) marker.
    """

    required: bool = False
    overdue_hours: float = 48.0

    def to_dict(self) -> dict[str, Any]:
        return {"required": self.required, "overdue_hours": self.overdue_hours}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReceiptDiscipline":
        try:
            return cls(
                required=bool(data.get("required", False)),
                overdue_hours=float(data.get("overdue_hours", 48.0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SchemaError(f"invalid receipt discipline: {data!r} ({exc})") from exc


@dataclass
class Policy:
    """Full governance policy: classes + tiers + receipt discipline."""

    classes: dict[str, ClassPolicy]
    tiers: dict[str, TierPolicy]
    receipt: ReceiptDiscipline
    irreversible_tier: str = "Tier2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "classes": {k: v.to_dict() for k, v in self.classes.items()},
            "tiers": {k: v.to_dict() for k, v in self.tiers.items()},
            "receipt": self.receipt.to_dict(),
            "irreversible_tier": self.irreversible_tier,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Policy":
        try:
            policy = cls(
                classes={k: ClassPolicy.from_dict(v) for k, v in data["classes"].items()},
                tiers={k: TierPolicy.from_dict(v) for k, v in data["tiers"].items()},
                receipt=ReceiptDiscipline.from_dict(data.get("receipt", {})),
                irreversible_tier=str(data.get("irreversible_tier", "Tier2")),
            )
        except (KeyError, AttributeError, TypeError) as exc:
            raise SchemaError(f"invalid policy document: {exc}") from exc
        policy.validate()
        return policy

    def validate(self) -> None:
        """Structural check. Raises `SchemaError` on any violation."""
        missing = [c for c in CLASS_IDS if c not in self.classes]
        if missing:
            raise SchemaError(f"missing classes: {missing}")
        for cid in self.classes:
            if cid not in CLASS_IDS:
                raise SchemaError(f"unknown class id: {cid!r}")
            if self.classes[cid].sla_hours < 0:
                raise SchemaError(f"{cid}: sla_hours must be >= 0")
        missing_tiers = [t for t in TIER_IDS if t not in self.tiers]
        if missing_tiers:
            raise SchemaError(f"missing tiers: {missing_tiers}")
        for tid, tier in self.tiers.items():
            if tid not in TIER_IDS:
                raise SchemaError(f"unknown tier id: {tid!r}")
            if tier.approval is Approval.QUORUM and tier.quorum_size < 1:
                raise SchemaError(f"{tid}: quorum_size must be >= 1")
            if tier.approval is not Approval.QUORUM and tier.quorum_size != 0:
                raise SchemaError(f"{tid}: quorum_size set without quorum approval")
        if self.receipt.overdue_hours <= 0:
            raise SchemaError("receipt.overdue_hours must be > 0")
        if self.irreversible_tier not in self.tiers:
            raise SchemaError(f"irreversible_tier {self.irreversible_tier!r} not in tiers")


def load_policy(path: str | Path) -> Policy:
    """Load a JSON policy file. (YAML upgrade path — see module docstring.)"""
    with Path(path).open(encoding="utf-8") as fh:
        return Policy.from_dict(json.load(fh))


def save_policy(policy: Policy, path: str | Path) -> None:
    """Write a policy to a JSON file (round-trip safe with `load_policy`)."""
    Path(path).write_text(
        json.dumps(policy.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
