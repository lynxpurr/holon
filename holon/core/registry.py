"""Agent registry (roster) — card store (agent / human / team).

Persistent layer: ``<repo_root>/registry/<seat>.json`` files. The directory
layout is a shim-facing convention (see docs/specs/REGISTRY-001.md); this
module owns the loader and its schema validation.

Governance deck (REGISTRY-002): ``<repo_root>/registry/seed/*.json`` holds
``human`` and ``team`` cards — the machine-readable charter (authority tiers,
team voting). Same loader discipline, same single-writer (git) write path as
agent cards: a charter revision is a card edit is one fabric commit.
"""
from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .adapter import AgentCard, CouplerType


class RegistryError(ValueError):
    """Raised when a registry card file violates the card schema."""


class DispatchModelError(RegistryError):
    """Dispatch refused because the agent row has no pinned model.

    Raised *before* any work is dispatched, so an unpinned seat can never be
    measured as if it were a model result. The message always names the seat and
    the card source (the file it was loaded from; absent only for a card built
    in memory), so the fix is locatable without grepping the deck.
    """

    def __init__(self, seat: str, coupler: CouplerType, source: Path | None = None) -> None:
        self.seat = seat
        self.coupler = coupler
        super().__init__(
            f"dispatch refused: agent card {seat!r} (coupler {coupler.value}) has no "
            f"pinned model; set \"model\" in its registry card or waive the row "
            f"explicitly in the PR body{_where(source)}"
        )


#: Couplers that address a seat rather than a model call: dispatching through them
#: measures a transport, not a model, so AC-1 pinning is waived for them.
_MODEL_EXEMPT_COUPLERS = frozenset({CouplerType.FILE, CouplerType.MAILBOX})


# ---------------------------------------------------------------------------
# Governance cards (REGISTRY-002): human & team card types + schemas
# ---------------------------------------------------------------------------


@dataclass
class VotingRules:
    """Team voting parameters (mirrors the deployed charter, e.g. DA v1)."""

    quorum: str  # "n/m" with 1 <= n <= m, e.g. "3/4"
    veto_window_hours: int | None = None


@dataclass
class HumanCard:
    """A human principal: authority tier, not a coupler seat."""

    id: str
    display_name: str
    authority_tier: str  # e.g. "L0"
    notes: str | None = None


@dataclass
class TeamCard:
    """A team: member card refs + voting rules. Flat (one level, by design)."""

    id: str
    display_name: str
    members: list[str] = field(default_factory=list)  # agent names / human ids
    voting: VotingRules = field(default_factory=lambda: VotingRules(quorum="1/1"))
    notes: str | None = None


#: Union of everything the registry can hold.
Card = AgentCard | HumanCard | TeamCard

_AGENT_FIELDS = frozenset(
    {"name", "coupler", "host", "capabilities", "parent_holon", "holons", "model"}
)
_HUMAN_FIELDS = frozenset({"type", "id", "display_name", "authority_tier", "notes"})
_TEAM_FIELDS = frozenset({"type", "id", "display_name", "members", "voting", "notes"})
_VOTING_FIELDS = frozenset({"quorum", "veto_window_hours"})
_QUORUM_RE = re.compile(r"([1-9]\d*)/([1-9]\d*)")


def _where(source: Path | None) -> str:
    return f" ({source})" if source is not None else ""


def _reject_unknown_fields(
    data: dict, allowed: frozenset[str], kind: str, ident: str, source: Path | None
) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise RegistryError(
            f"{kind} card {ident!r} has unknown field(s): {', '.join(extra)} "
            f"(allowed: {', '.join(sorted(allowed - {'type'}))}){_where(source)}"
        )


def _required_string(
    data: dict, field_name: str, kind: str, ident: str, source: Path | None
) -> str:
    value = data.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(
            f"{kind} card {ident!r} is missing a non-empty string {field_name!r}"
            f"{_where(source)}"
        )
    return value


def _optional_notes(data: dict, kind: str, ident: str, source: Path | None) -> str | None:
    notes = data.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise RegistryError(
            f"{kind} card {ident!r} field 'notes' must be a string or null{_where(source)}"
        )
    return notes


def _human_from_data(data: object, source: Path | None = None) -> HumanCard:
    """Validate one parsed ``human`` card payload against the schema."""
    if not isinstance(data, dict):
        raise RegistryError(f"card payload must be a JSON object{_where(source)}")
    ident = str(data.get("id", "?"))
    _reject_unknown_fields(data, _HUMAN_FIELDS, "human", ident, source)
    return HumanCard(
        id=_required_string(data, "id", "human", ident, source),
        display_name=_required_string(data, "display_name", "human", ident, source),
        authority_tier=_required_string(data, "authority_tier", "human", ident, source),
        notes=_optional_notes(data, "human", ident, source),
    )


def _team_from_data(data: object, source: Path | None = None) -> TeamCard:
    """Validate one parsed ``team`` card payload against the schema."""
    if not isinstance(data, dict):
        raise RegistryError(f"card payload must be a JSON object{_where(source)}")
    ident = str(data.get("id", "?"))
    _reject_unknown_fields(data, _TEAM_FIELDS, "team", ident, source)
    card_id = _required_string(data, "id", "team", ident, source)
    where = _where(source)
    members = data.get("members")
    if (
        not isinstance(members, list)
        or not members
        or not all(isinstance(m, str) and m.strip() for m in members)
    ):
        raise RegistryError(
            f"team card {card_id!r} field 'members' must be a non-empty list of "
            f"card-id strings{where}"
        )
    if len(set(members)) != len(members):
        raise RegistryError(f"team card {card_id!r} has duplicate member refs{where}")
    voting = data.get("voting")
    if not isinstance(voting, dict):
        raise RegistryError(f"team card {card_id!r} is missing the 'voting' object{where}")
    _reject_unknown_fields(voting, _VOTING_FIELDS, "team", card_id, source)
    quorum = voting.get("quorum")
    m = _QUORUM_RE.fullmatch(quorum) if isinstance(quorum, str) else None
    if m is None or int(m.group(1)) > int(m.group(2)):
        raise RegistryError(
            f"team card {card_id!r} voting.quorum must be \"n/m\" with 1 <= n <= m "
            f"(e.g. \"3/4\"), got {quorum!r}{where}"
        )
    veto = voting.get("veto_window_hours")
    if veto is not None and (isinstance(veto, bool) or not isinstance(veto, int) or veto <= 0):
        raise RegistryError(
            f"team card {card_id!r} voting.veto_window_hours must be a positive "
            f"integer, got {veto!r}{where}"
        )
    return TeamCard(
        id=card_id,
        display_name=_required_string(data, "display_name", "team", card_id, source),
        members=list(members),
        voting=VotingRules(quorum=quorum, veto_window_hours=veto),
        notes=_optional_notes(data, "team", card_id, source),
    )


def card_key(card: Card) -> str:
    """Stable registry key: agent ``name`` or governance card ``id``."""
    return card.name if isinstance(card, AgentCard) else card.id


def card_kind(card: Card) -> str:
    """"agent" / "human" / "team"."""
    if isinstance(card, AgentCard):
        return "agent"
    return type(card).__name__.removesuffix("Card").lower()


def card_to_dict(card: Card) -> dict[str, object]:
    """Serialize any card to its plain-dict, JSON-ready form (round-trippable).

    Agent cards keep their historical shape (REGISTRY-001 consumers depend on
    it); human/team cards carry a leading ``"type"`` discriminator.
    """
    d = dataclasses.asdict(card)
    if isinstance(card, AgentCard):
        d["coupler"] = card.coupler.value
        # Keep the pre-existing agent-card shape for unpinned rows —
        # an absent model serializes exactly as it loaded (no `"model": null` noise).
        if card.model is None:
            d.pop("model", None)
        # loader provenance is never part of the card payload
        d.pop("source", None)
    else:
        # governance cards: omit None-valued optional fields so a minimal
        # card serializes back to exactly its source payload
        d = {k: v for k, v in d.items() if v is not None}
        d = {"type": card_kind(card), **d}
    return d


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------


def _card_from_data(data: object, source: Path | None = None) -> AgentCard:
    """Validate one parsed card payload against the AgentCard schema."""
    where = _where(source)
    if not isinstance(data, dict):
        raise RegistryError(f"card payload must be a JSON object{where}")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise RegistryError(f"card is missing a non-empty string 'name'{where}")
    # Same discipline as the governance cards: a misspelled key ("modle",
    # "capabilites") must fail loud, never be silently dropped.
    _reject_unknown_fields(data, _AGENT_FIELDS, "agent", name, source)
    try:
        coupler = CouplerType(data.get("coupler", "mailbox"))
    except ValueError:
        valid = [c.value for c in CouplerType]
        raise RegistryError(f"card {name!r} has invalid coupler{where}: {data.get('coupler')!r} (expected one of {valid})") from None
    for field_name, types in (("capabilities", list), ("holons", list)):
        value = data.get(field_name, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise RegistryError(f"card {name!r} field {field_name!r} must be a list of strings{where}")
    for field_name in ("host", "parent_holon"):
        value = data.get(field_name)
        if value is not None and not isinstance(value, str):
            raise RegistryError(f"card {name!r} field {field_name!r} must be a string or null{where}")
    model = data.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise RegistryError(
            f"card {name!r} field 'model' must be a non-empty string or null{where}"
        )
    return AgentCard(
        name=name,
        coupler=coupler,
        host=data.get("host"),
        capabilities=data.get("capabilities", []),
        parent_holon=data.get("parent_holon"),
        holons=data.get("holons", []),
        model=model,
        source=source,
    )


def _load_json_cards(paths: list[Path]) -> list[object]:
    """Parse each JSON file (name order); raise RegistryError on bad JSON."""
    payloads: list[object] = []
    for path in sorted(paths):
        try:
            payloads.append(json.loads(path.read_text()))
        except json.JSONDecodeError as e:
            raise RegistryError(f"invalid JSON in {path}: {e}") from None
    return payloads


def load_cards(repo_root: str | Path) -> list[AgentCard]:
    """Load all agent cards from ``<repo_root>/registry/*.json`` (name order).

    Raises :class:`RegistryError` on any file that is not valid JSON or
    violates the agent-card schema. A missing ``registry/`` directory yields
    an empty list.
    """
    reg_dir = Path(repo_root) / "registry"
    if not reg_dir.is_dir():
        return []
    paths = sorted(reg_dir.glob("*.json"))
    return [
        _card_from_data(payload, path)
        for path, payload in zip(paths, _load_json_cards(paths))
    ]


def load_seed_deck(repo_root: str | Path) -> list[HumanCard | TeamCard]:
    """Load the governance seed deck from ``<repo_root>/registry/seed/*.json``.

    Every seed card must declare ``"type": "human" | "team"``. A missing
    ``registry/seed/`` directory yields an empty deck.
    """
    seed_dir = Path(repo_root) / "registry" / "seed"
    if not seed_dir.is_dir():
        return []
    cards: list[HumanCard | TeamCard] = []
    for path in sorted(seed_dir.glob("*.json")):
        payload = _load_json_cards([path])[0]
        card_type = payload.get("type") if isinstance(payload, dict) else None
        if card_type == "human":
            cards.append(_human_from_data(payload, path))
        elif card_type == "team":
            cards.append(_team_from_data(payload, path))
        else:
            raise RegistryError(
                f"seed card{_where(path)} must declare "
                f'"type": "human" or "team", got {card_type!r}'
            )
    return cards


def ensure_dispatch_model(card: AgentCard, source: Path | None = None) -> str:
    """Fail closed unless the agent row has a pinned model.

    Returns the pinned model id for a dispatchable card. Raises
    :class:`DispatchModelError` (naming the seat) when the row is unpinned and the
    coupler actually dispatches to a model. file / mailbox seats are transport-only
    and therefore exempt: they are never measured as a model.
    """
    if card.coupler in _MODEL_EXEMPT_COUPLERS:
        return card.model or ""
    model = (card.model or "").strip()
    if not model:
        raise DispatchModelError(card.name, card.coupler, source)
    return model


def dispatch_blockers(cards: list[Card]) -> list[str]:
    """Seats that would refuse dispatch under AC-1, as locatable one-liners."""
    blockers: list[str] = []
    for card in cards:
        if not isinstance(card, AgentCard):
            continue
        try:
            ensure_dispatch_model(card, getattr(card, "source", None))
        except DispatchModelError as e:
            blockers.append(str(e))
    return blockers


def validate_deck(cards: list[Card]) -> None:
    """Deck-level coherence checks (single-writer deck, refs must resolve).

    - card keys (agent ``name`` / governance ``id``) must be unique;
    - every team member ref must resolve to an agent or human card in the deck
      (teams cannot nest — flat by design, REGISTRY-002 non-goal).
    """
    kinds: dict[str, str] = {}
    for card in cards:
        key = card_key(card)
        if key in kinds:
            raise RegistryError(
                f"duplicate card id {key!r}: {card_kind(card)} card collides with "
                f"existing {kinds[key]} card"
            )
        kinds[key] = card_kind(card)
    addressable = {
        card_key(c) for c in cards if isinstance(c, (AgentCard, HumanCard))
    }
    for card in cards:
        if not isinstance(card, TeamCard):
            continue
        for member in card.members:
            if member not in addressable:
                raise RegistryError(
                    f"team card {card.id!r} member {member!r} does not resolve to "
                    f"any agent or human card"
                )


def load_deck(repo_root: str | Path) -> Registry:
    """Load the full deck — agent cards + governance seed deck — validated.

    The one-stop loader behind ``registry list`` / ``registry get`` /
    ``registry validate`` (and the MCP registry surface): schema-validated
    per file, then deck-coherent (unique ids, member refs resolve).
    """
    cards: list[Card] = [*load_cards(repo_root), *load_seed_deck(repo_root)]
    validate_deck(cards)
    reg = Registry()
    for card in cards:
        reg.register(card)
    return reg


class Registry:
    def __init__(self) -> None:
        self._cards: dict[str, Card] = {}

    def register(self, card: Card) -> None:
        self._cards[card_key(card)] = card

    def get(self, name: str) -> Card:
        try:
            return self._cards[name]
        except KeyError:
            raise KeyError(
                f"unknown card {name!r}: no card registered under this id "
                f"(check that registry/{name}.json or registry/seed/{name}.json exists)"
            ) from None

    def all(self) -> list[Card]:
        return list(self._cards.values())
