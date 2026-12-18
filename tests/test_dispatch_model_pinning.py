"""Model pinning is fail-closed, and the refusal names the seat.

Motivation: agent cards could not carry a model at all, and the loader
silently dropped unknown keys.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from holon.console.cli import app
from holon.core.adapter import AgentCard, CouplerType
from holon.core.registry import (
    DispatchModelError,
    RegistryError,
    card_to_dict,
    dispatch_blockers,
    ensure_dispatch_model,
    load_cards,
    load_deck,
)


def _deck(tmp_path: Path, *cards: dict) -> Path:
    reg = tmp_path / "registry"
    reg.mkdir()
    for card in cards:
        (reg / f"{card['name']}.json").write_text(json.dumps(card))
    return tmp_path


def _api_card(name: str = "seat_c", model: str | None = None) -> dict:
    card: dict = {"name": name, "coupler": "api"}
    if model is not None:
        card["model"] = model
    return card


def test_agent_card_can_carry_a_model() -> None:
    card = AgentCard(name="seat_c", coupler=CouplerType.API, model="zhipu/glm-5.3-flash")
    assert card.model == "zhipu/glm-5.3-flash"
    assert card_to_dict(card)["model"] == "zhipu/glm-5.3-flash"


def test_loader_round_trips_model(tmp_path: Path) -> None:
    root = _deck(tmp_path, _api_card(model="zhipu/glm-5.3-flash"))
    (card,) = load_cards(root)
    assert card.model == "zhipu/glm-5.3-flash"
    assert card_to_dict(card)["model"] == "zhipu/glm-5.3-flash"


def test_loader_rejects_empty_model(tmp_path: Path) -> None:
    root = _deck(tmp_path, _api_card(model="  "))
    with pytest.raises(RegistryError) as exc:
        load_cards(root)
    assert "model" in str(exc.value)


def test_dispatch_refused_for_unpinned_api_seat() -> None:
    card = AgentCard(name="seat_a-kimi", coupler=CouplerType.API)
    with pytest.raises(DispatchModelError) as exc:
        ensure_dispatch_model(card)
    message = str(exc.value)
    assert "seat_a-kimi" in message
    assert "api" in message
    assert "model" in message


def test_dispatch_refused_for_empty_model_string() -> None:
    card = AgentCard(name="seat_a-opencode", coupler=CouplerType.CLI, model=" ")
    with pytest.raises(DispatchModelError):
        ensure_dispatch_model(card)


def test_dispatch_allowed_when_model_pinned() -> None:
    card = AgentCard(name="seat_b", coupler=CouplerType.API, model="zhipu-coding-plan/glm-5.3")
    assert ensure_dispatch_model(card) == "zhipu-coding-plan/glm-5.3"


@pytest.mark.parametrize("coupler", [CouplerType.FILE, CouplerType.MAILBOX])
def test_transport_couplers_are_exempt(coupler: CouplerType) -> None:
    card = AgentCard(name="dualrun", coupler=coupler)
    assert ensure_dispatch_model(card) == ""


def test_dispatch_blockers_lists_only_dispatching_seats(tmp_path: Path) -> None:
    root = _deck(
        tmp_path,
        _api_card("seat_c"),
        _api_card("seat_b", model="zhipu-coding-plan/glm-5.3"),
        {"name": "dualrun", "coupler": "file"},
    )
    blockers = dispatch_blockers(load_cards(root))
    assert len(blockers) == 1
    assert "seat_c" in blockers[0]


def test_cli_dispatch_check_exits_non_zero_on_unpinned_seat(tmp_path: Path) -> None:
    _deck(tmp_path, _api_card("seat_c"))
    result = CliRunner().invoke(app, ["registry", "dispatch-check", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "seat_c" in (result.output + str(result.exception or ""))


def test_cli_dispatch_check_passes_on_pinned_deck(tmp_path: Path) -> None:
    _deck(
        tmp_path,
        _api_card("seat_c", model="zhipu/glm-5.3-flash"),
        {"name": "dualrun", "coupler": "file"},
    )
    result = CliRunner().invoke(app, ["registry", "dispatch-check", "--repo", str(tmp_path)])
    assert result.exit_code == 0, result.output


def test_repo_deck_still_loads_and_reports_current_blockers() -> None:
    """The shipped deck is pinned (AC-1 deck-pinning): zero blockers, exact ids."""
    repo = Path(__file__).resolve().parents[1]
    cards = load_deck(repo).all()
    assert dispatch_blockers(cards) == []
    pinned = {
        c.name: c.model
        for c in cards
        if isinstance(c, AgentCard) and c.coupler not in (CouplerType.FILE, CouplerType.MAILBOX)
    }
    assert pinned == {
        "seat_a": "provider-a/main",
        "seat_b": "provider-b/agent",
        "seat_c": "provider-a/main",
    }


def test_loader_records_card_source_and_refusal_names_the_file(tmp_path: Path) -> None:
    """The refusal must be locatable without grepping the deck."""
    root = _deck(tmp_path, _api_card("seat_c"))
    (card,) = load_cards(root)
    assert card.source == root / "registry" / "seat_c.json"

    blockers = dispatch_blockers([card])
    assert len(blockers) == 1
    assert "seat_c.json" in blockers[0]


def test_card_to_dict_omits_loader_source(tmp_path: Path) -> None:
    """Provenance is loader state, never part of the serialized card payload."""
    root = _deck(tmp_path, _api_card("seat_c", model="zhipu/glm-5.3-flash"))
    (card,) = load_cards(root)
    payload = card_to_dict(card)
    assert "source" not in payload
    assert payload["model"] == "zhipu/glm-5.3-flash"
