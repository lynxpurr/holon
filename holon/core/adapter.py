"""Coupler (adapter) interface — normalized addressing primitives.

Pillar 2: any agent is addressable via call / post / poll.
Railway narrative lives in docs/terminology.md (narrative layer only).
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class CouplerType(str, enum.Enum):
    API = "api"          # sync call (provider-a gateway, provider-b REST)
    CLI = "cli"          # call/poll (OpenCode, Codex, Gemini CLI, ...)
    MAILBOX = "mailbox"  # post/poll (desktop agents, human bridge)
    HUMAN = "human"      # post via feishu/telegram (graded P0/P1/P2)
    FILE = "file"        # read-only file tooling (dualrun utility seats; DUALLANE-001 Q1:
                         # shadows the L1 bridge onto the fabric without
                         # impersonating a real seat — not a delivery coupler)


@dataclass
class AgentCard:
    """Registry entry for one holon.

    Ontology layer: parent_holon/holons encode the holarchy
    (seat -> sub-agent -> ACP-driven worker).
    """

    name: str
    coupler: CouplerType
    host: str | None = None
    capabilities: list[str] = field(default_factory=list)
    parent_holon: str | None = None
    holons: list[str] = field(default_factory=list)
    # The model a dispatch round would measure. Appended last so the
    # historical positional field order stays intact. None means unpinned: a
    # dispatching coupler (api/cli) must refuse to run (see
    # registry.ensure_dispatch_model), while file/mailbox seats are waived.
    model: str | None = None
    # Loader provenance: the card file this row was parsed from. Never
    # serialized (card_to_dict drops it) and excluded from equality/repr, so a
    # card loaded from disk still compares equal to the same card built in
    # memory. It exists so a refusal can name the file, not just the seat.
    source: Path | None = field(default=None, compare=False, repr=False)


class Adapter(Protocol):
    """Normalized addressing primitives. Implement per harness."""

    def call(self, agent: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    def post(self, agent: str, message: dict[str, Any]) -> str: ...
    def poll(self, agent: str, since: str | None = None) -> list[dict[str, Any]]: ...
