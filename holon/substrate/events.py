"""Event schema for the substrate fabric — typed events + per-kind payload validation.

kind ∈ {task, claim, receipt, wake, approval, state, bridge-mirror, escalation, escalation-refusal}.
Invalid payloads raise SubstrateError (spec: SUBSTRATE-001; bridge-mirror:
DUALLANE-001 — dual-run shadow events, payload-by-reference; escalation:
WAKEGRID-002 — station auto-posted escalations, deadline FORBIDDEN on payload
as the structural anti-loop wall: the runner's escalation trigger is exactly
`payload['deadline']` being an overdue str, so an escalation event without
that field can never escalate again).
"""
from __future__ import annotations

import dataclasses
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

_KINDS = (
    "task",
    "claim",
    "receipt",
    "wake",
    "approval",
    "state",
    "bridge-mirror",
    "escalation",
    "escalation-refusal",
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_ISO8601_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00$")


class SubstrateError(ValueError):
    """Raised for invalid events or fabric violations."""


def now_iso() -> str:
    """Current time as ISO8601 UTC (with +00:00 offset)."""
    return datetime.now(UTC).isoformat()


@dataclass
class Event:
    """One append-only fabric event (commit = one event)."""

    actor: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    refs: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ts: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        _validate(self)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        fields = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in fields})


def _validate(ev: Event) -> None:
    if ev.kind not in _KINDS:
        raise SubstrateError(f"unknown kind {ev.kind!r}; must be one of {_KINDS}")
    if not isinstance(ev.actor, str) or not ev.actor:
        raise SubstrateError("actor must be a non-empty seat id")
    if not isinstance(ev.payload, dict):
        raise SubstrateError("payload must be a dict")
    if not isinstance(ev.meta, dict):
        raise SubstrateError("meta must be a dict")
    if not isinstance(ev.refs, list) or not all(isinstance(r, str) for r in ev.refs):
        raise SubstrateError("refs must be a list[str] of prior event ids")
    if not isinstance(ev.id, str) or not ev.id:
        raise SubstrateError("id must be a non-empty uuid string")
    try:
        uuid.UUID(ev.id)
    except ValueError as exc:
        raise SubstrateError(f"id is not a valid uuid: {ev.id!r}") from exc
    if not isinstance(ev.ts, str) or not _ISO8601_UTC.match(ev.ts):
        raise SubstrateError(f"ts must be ISO8601 UTC (+00:00), got {ev.ts!r}")

    match ev.kind:
        case "receipt":
            evidence = ev.payload.get("evidence")
            if not isinstance(evidence, list) or not all(
                isinstance(line, str) for line in evidence
            ):
                raise SubstrateError(
                    "receipt payload must contain 'evidence': list[str] of evidence lines"
                )
        case "state":
            if "from" not in ev.payload or "to" not in ev.payload:
                raise SubstrateError("state payload must contain 'from' and 'to'")
        case "bridge-mirror":
            # DUALLANE-001: one bridge file → one shadow event, payload-by-reference.
            for key in ("to", "path", "sha256"):
                value = ev.payload.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise SubstrateError(
                        f"bridge-mirror payload must contain non-empty string {key!r}"
                    )
            if not _SHA256_RE.match(ev.payload["sha256"]):
                raise SubstrateError(
                    "bridge-mirror payload 'sha256' must be 64 lowercase hex chars"
                )
            revision = ev.payload.get("revision")
            if revision is not None:
                # STALE-DRIFT-001 option A: a re-anchor numbers itself and must
                # cite the anchor it supersedes (append-only audit trail).
                if not isinstance(revision, int) or isinstance(revision, bool) or revision < 2:
                    raise SubstrateError(
                        "bridge-mirror payload 'revision' must be an int >= 2 "
                        "(a first anchor carries no revision)"
                    )
                supersedes = ev.payload.get("supersedes")
                if not isinstance(supersedes, str) or not supersedes.strip():
                    raise SubstrateError(
                        "bridge-mirror payload with 'revision' must cite the "
                        "superseded anchor event id in 'supersedes'"
                    )
        case "escalation":
            # WAKEGRID-002 C0: station auto-posted escalation. `deadline` is
            # FORBIDDEN here — the structural anti-loop wall (see module doc).
            target = ev.payload.get("to")
            if not isinstance(target, str) or not target.strip():
                raise SubstrateError("escalation payload must contain non-empty string 'to'")
            if "deadline" in ev.payload:
                raise SubstrateError(
                    "escalation payload must NOT contain 'deadline' (structural anti-loop)"
                )
            elapsed = ev.payload.get("elapsed")
            if elapsed is not None and (not isinstance(elapsed, int) or isinstance(elapsed, bool)):
                raise SubstrateError(
                    "escalation payload 'elapsed' must be an int (seconds overdue) when present"
                )
            if not ev.refs or not all(isinstance(r, str) and r for r in ev.refs):
                raise SubstrateError(
                    "escalation refs must cite the originating post id (non-empty list[str])"
                )
        case "escalation-refusal":
            # A refused governed post leaves an auditable
            # trace. Two structural walls, same reasoning as `escalation`:
            #   - no `deadline`: the runner escalation trigger is exactly an
            #     overdue payload["deadline"], so a refusal can never escalate;
            #   - no `to`: the runner wake trigger is exactly
            #     payload["to"] == seat, and a refusal is an event, not a page
            #     (no notification path for refusals).
            seat = ev.payload.get("seat")
            if not isinstance(seat, str) or not seat.strip():
                raise SubstrateError(
                    "escalation-refusal payload must contain non-empty string seat"
                )
            remaining = ev.payload.get("remaining")
            if (
                not isinstance(remaining, int)
                or isinstance(remaining, bool)
                or remaining < 0
            ):
                raise SubstrateError(
                    "escalation-refusal payload remaining must be an int >= 0"
                )
            rearm = ev.payload.get("rearm")
            if not isinstance(rearm, str) or not _ISO8601_UTC.match(rearm):
                raise SubstrateError(
                    "escalation-refusal payload rearm must be ISO8601 UTC (+00:00)"
                )
            for forbidden in ("deadline", "to"):
                if forbidden in ev.payload:
                    raise SubstrateError(
                        f"escalation-refusal payload must NOT contain {forbidden!r} "
                        "(structural: no re-escalation, no wake/page)"
                    )
            if not ev.refs or not all(isinstance(r, str) and r for r in ev.refs):
                raise SubstrateError(
                    "escalation-refusal refs must cite the originating post id "
                    "(non-empty list[str])"
                )
