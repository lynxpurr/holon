"""REGISTRY-002 tests — human/team governance cards: schema, deck coherence, CLI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from holon.console.cli import app
from holon.core.registry import (
    HumanCard,
    Registry,
    RegistryError,
    TeamCard,
    VotingRules,
    card_key,
    card_kind,
    card_to_dict,
    load_cards,
    load_deck,
    load_seed_deck,
    validate_deck,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

HUMAN = {
    "type": "human",
    "id": "principal",
    "display_name": "principal",
    "authority_tier": "L0",
    "notes": "principal",
}

TEAM = {
    "type": "team",
    "id": "cabinet",
    "display_name": "Four-Seat Cabinet",
    "members": ["seat_a", "principal"],
    "voting": {"quorum": "3/4", "veto_window_hours": 48},
}

AGENT = {
    "name": "seat_a",
    "coupler": "api",
    "host": "seat-host",
    "capabilities": ["research"],
    "parent_holon": "fleet",
    "holons": [],
}


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _deck_dir(tmp_path: Path) -> Path:
    return tmp_path / "registry"


def _seed_dir(tmp_path: Path) -> Path:
    return tmp_path / "registry" / "seed"


# ---------------------------------------------------------------------------
# Schema round-trip
# ---------------------------------------------------------------------------


def test_human_card_round_trip(tmp_path):
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    (card,) = load_seed_deck(tmp_path)
    assert isinstance(card, HumanCard)
    assert (card.id, card.display_name, card.authority_tier, card.notes) == (
        "principal",
        "principal",
        "L0",
        "principal",
    )
    assert card_to_dict(card) == HUMAN  # serialize == source payload


def test_team_card_round_trip(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    cards = load_seed_deck(tmp_path)
    team = next(c for c in cards if card_kind(c) == "team")
    assert isinstance(team, TeamCard)
    assert team.members == ["seat_a", "principal"]
    assert team.voting == VotingRules(quorum="3/4", veto_window_hours=48)
    assert card_to_dict(team) == TEAM  # serialize == source payload


def test_missing_seed_dir_is_empty(tmp_path):
    assert load_seed_deck(tmp_path) == []


# ---------------------------------------------------------------------------
# Invalid cards rejected with clear errors
# ---------------------------------------------------------------------------


def test_rejects_missing_type(tmp_path):
    _write(_seed_dir(tmp_path) / "x.json", {"id": "x", "display_name": "X"})
    with pytest.raises(RegistryError, match='"type"'):
        load_seed_deck(tmp_path)


def test_rejects_unknown_type(tmp_path):
    _write(_seed_dir(tmp_path) / "x.json", {"type": "org", "id": "x"})
    with pytest.raises(RegistryError, match="'org'"):
        load_seed_deck(tmp_path)


def test_rejects_unknown_field_human(tmp_path):
    _write(_seed_dir(tmp_path) / "principal.json", {**HUMAN, "seat": "agent:main"})
    with pytest.raises(RegistryError, match="unknown field.*seat"):
        load_seed_deck(tmp_path)


def test_rejects_unknown_field_team(tmp_path):
    _write(_seed_dir(tmp_path) / "cabinet.json", {**TEAM, "chair": "principal"})
    with pytest.raises(RegistryError, match="unknown field.*chair"):
        load_seed_deck(tmp_path)


def test_rejects_unknown_field_voting(tmp_path):
    _write(
        _seed_dir(tmp_path) / "cabinet.json",
        {**TEAM, "voting": {"quorum": "3/4", "supermajority": True}},
    )
    with pytest.raises(RegistryError, match="unknown field.*supermajority"):
        load_seed_deck(tmp_path)


def test_rejects_missing_quorum(tmp_path):
    _write(_seed_dir(tmp_path) / "cabinet.json", {**TEAM, "voting": {}})
    with pytest.raises(RegistryError, match="quorum"):
        load_seed_deck(tmp_path)
    bad = {k: v for k, v in TEAM.items() if k != "voting"}
    _write(_seed_dir(tmp_path) / "cabinet.json", bad)
    with pytest.raises(RegistryError, match="'voting'"):
        load_seed_deck(tmp_path)


def test_rejects_bad_quorum_format(tmp_path):
    for quorum in ("3of4", "5/4", "0/4", "3", 3, None):
        _write(_seed_dir(tmp_path) / "cabinet.json", {**TEAM, "voting": {"quorum": quorum}})
        with pytest.raises(RegistryError, match="quorum"):
            load_seed_deck(tmp_path)


def test_rejects_bad_veto_window(tmp_path):
    for veto in (0, -48, "48", True):
        _write(
            _seed_dir(tmp_path) / "cabinet.json",
            {**TEAM, "voting": {"quorum": "3/4", "veto_window_hours": veto}},
        )
        with pytest.raises(RegistryError, match="veto_window_hours"):
            load_seed_deck(tmp_path)


def test_rejects_bad_members(tmp_path):
    for members in ([], "seat_a", ["seat_a", "seat_a"], [42], ["  "]):
        _write(_seed_dir(tmp_path) / "cabinet.json", {**TEAM, "members": members})
        with pytest.raises(RegistryError, match="members|duplicate"):
            load_seed_deck(tmp_path)


def test_rejects_missing_required_strings(tmp_path):
    for drop in ("id", "display_name", "authority_tier"):
        _write(_seed_dir(tmp_path) / "principal.json", {k: v for k, v in HUMAN.items() if k != drop})
        with pytest.raises(RegistryError, match=drop):
            load_seed_deck(tmp_path)


def test_rejects_bad_notes(tmp_path):
    _write(_seed_dir(tmp_path) / "principal.json", {**HUMAN, "notes": 7})
    with pytest.raises(RegistryError, match="notes"):
        load_seed_deck(tmp_path)


def test_rejects_non_dict_payload_and_bad_json(tmp_path):
    (_seed_dir(tmp_path) / "x.json").parent.mkdir(parents=True, exist_ok=True)
    (_seed_dir(tmp_path) / "x.json").write_text(json.dumps(["not", "a", "dict"]))
    with pytest.raises(RegistryError, match='"type"'):
        load_seed_deck(tmp_path)
    (_seed_dir(tmp_path) / "x.json").write_text("{not json")
    with pytest.raises(RegistryError, match="invalid JSON"):
        load_seed_deck(tmp_path)


# ---------------------------------------------------------------------------
# Deck coherence
# ---------------------------------------------------------------------------


def test_dangling_member_ref_rejected(tmp_path):
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)  # no seat_a/principal cards exist
    with pytest.raises(RegistryError, match="member 'seat_a' does not resolve"):
        load_deck(tmp_path)


def test_team_ref_in_members_rejected_flat_deck(tmp_path):
    team_a = {**TEAM, "id": "alpha", "members": ["seat_a"]}
    team_b = {**TEAM, "id": "beta", "members": ["alpha"]}  # team -> team nesting
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "alpha.json", team_a)
    _write(_seed_dir(tmp_path) / "beta.json", team_b)
    with pytest.raises(RegistryError, match="member 'alpha' does not resolve"):
        load_deck(tmp_path)


def test_duplicate_card_id_rejected(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "seat_a.json", {**HUMAN, "id": "seat_a"})
    with pytest.raises(RegistryError, match="duplicate card id 'seat_a'"):
        load_deck(tmp_path)


def test_agent_cards_not_loaded_from_seed_dir(tmp_path):
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    assert load_cards(tmp_path) == []  # agents come from registry/*.json only


def test_registry_mixed_get_and_all(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    reg = load_deck(tmp_path)
    assert {card_key(c) for c in reg.all()} == {"seat_a", "principal", "cabinet"}
    assert card_kind(reg.get("principal")) == "human"
    assert card_kind(reg.get("cabinet")) == "team"
    assert card_kind(reg.get("seat_a")) == "agent"


def test_register_accepts_all_kinds_overwrite_semantics():
    reg = Registry()
    reg.register(HumanCard(id="h", display_name="H", authority_tier="L2"))
    reg.register(TeamCard(id="t", display_name="T", members=["h"], voting=VotingRules("1/1")))
    assert card_key(reg.get("h")) == "h"
    assert reg.get("t").voting.quorum == "1/1"


# ---------------------------------------------------------------------------
# Repo seed deck (acceptance: dogfood fleet data validates)
# ---------------------------------------------------------------------------


def test_repo_seed_deck_validates():
    reg = load_deck(REPO_ROOT)
    kinds = {card_key(c): card_kind(c) for c in reg.all()}
    assert kinds.get("principal") == "human"
    assert kinds.get("cabinet") == "team"
    for seat in ("seat_a", "seat_b", "seat_c", "seat_d"):
        assert kinds.get(seat) == "agent", f"missing fleet roster card: {seat}"
    cabinet = reg.get("cabinet")
    assert cabinet.voting.quorum == "3/4"
    assert cabinet.voting.veto_window_hours == 48
    assert sorted(cabinet.members) == ["seat_a", "seat_b", "seat_c", "seat_d"]
    validate_deck(reg.all())  # idempotent: re-check passes


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------

runner = CliRunner()


def _cli(*args: str):
    return runner.invoke(app, ["registry", *args])


def test_cli_list_shows_both_new_types(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    result = _cli("list", "--repo", str(tmp_path))
    assert result.exit_code == 0
    assert "human" in result.output and "principal" in result.output
    assert "team" in result.output and "cabinet" in result.output
    assert "agent" in result.output and "seat_a" in result.output


def test_cli_get_round_trips(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    for card_id, expected in (("cabinet", TEAM), ("principal", HUMAN), ("seat_a", AGENT)):
        result = _cli("get", card_id, "--repo", str(tmp_path))
        assert result.exit_code == 0
        assert json.loads(result.output) == expected


def test_cli_get_unknown_id_fails(tmp_path):
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    result = _cli("get", "ghost", "--repo", str(tmp_path))
    assert result.exit_code == 1


def test_cli_validate_ok(tmp_path):
    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    result = _cli("validate", "--repo", str(tmp_path))
    assert result.exit_code == 0
    assert "OK" in result.output
    assert "1 agent" in result.output and "1 human" in result.output and "1 team" in result.output


def test_cli_validate_dangling_member_fails(tmp_path):
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    result = _cli("validate", "--repo", str(tmp_path))
    assert result.exit_code == 1


def test_cli_validate_repo_root_ok():
    result = _cli("validate", "--repo", str(REPO_ROOT))
    assert result.exit_code == 0
    assert "OK" in result.output


# ---------------------------------------------------------------------------
# MCP load path (existing registry_list/card_get surface covers new types)
# ---------------------------------------------------------------------------


def test_mcp_load_registry_covers_new_types(tmp_path):
    from holon.mcp_server.config import load_settings
    from holon.mcp_server.server import _load_registry

    _write(_deck_dir(tmp_path) / "seat_a.json", AGENT)
    _write(_seed_dir(tmp_path) / "principal.json", HUMAN)
    _write(_seed_dir(tmp_path) / "cabinet.json", TEAM)
    (bridge := tmp_path / "bridge").mkdir()
    settings = load_settings(repo=tmp_path, bridge_root=bridge)
    reg = _load_registry(settings)
    assert card_to_dict(reg.get("principal")) == HUMAN
    assert card_to_dict(reg.get("cabinet")) == TEAM
