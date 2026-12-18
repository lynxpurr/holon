"""HOLON-011 tests — core registry loader (load_cards) migrated from the shim."""
from __future__ import annotations

import json

import pytest

from holon.core.registry import Registry, RegistryError, load_cards


def _write_card(repo, seat: str, **overrides) -> None:
    card = {
        "name": seat,
        "coupler": "mailbox",
        "capabilities": ["post", "poll"],
        "parent_holon": "fleet",
        "holons": [],
    }
    card.update(overrides)
    reg = repo / "registry"
    reg.mkdir(exist_ok=True)
    (reg / f"{seat}.json").write_text(json.dumps(card))


def test_load_cards_valid(tmp_path):
    _write_card(tmp_path, "seat_d")
    _write_card(tmp_path, "principal", coupler="human", host=None, parent_holon=None)
    cards = load_cards(tmp_path)
    assert [c.name for c in cards] == ["principal", "seat_d"]  # name order
    principal = cards[0]
    assert principal.coupler.value == "human"
    assert principal.capabilities == ["post", "poll"]


def test_load_cards_missing_dir_is_empty(tmp_path):
    assert load_cards(tmp_path) == []


def test_load_cards_rejects_unknown_keys(tmp_path):
    """A misspelled key must fail loud, never be silently dropped."""
    _write_card(tmp_path, "seat_d", extra_field="whatever")
    with pytest.raises(RegistryError, match="unknown field.*extra_field"):
        load_cards(tmp_path)


def test_load_cards_rejects_misspelled_model(tmp_path):
    """`modle` must not read as an unpinned-but-valid card."""
    _write_card(tmp_path, "seat_d", coupler="api", modle="zhipu/glm-5.3")
    with pytest.raises(RegistryError, match="unknown field.*modle"):
        load_cards(tmp_path)


def test_load_cards_rejects_invalid_json(tmp_path):
    reg = tmp_path / "registry"
    reg.mkdir()
    (reg / "seat_d.json").write_text("{not json")
    with pytest.raises(RegistryError, match="invalid JSON"):
        load_cards(tmp_path)


def test_load_cards_rejects_bad_coupler(tmp_path):
    _write_card(tmp_path, "seat_d", coupler="carrier-pigeon")
    with pytest.raises(RegistryError, match="invalid coupler"):
        load_cards(tmp_path)


def test_load_cards_rejects_missing_name(tmp_path):
    _write_card(tmp_path, "seat_d")
    (tmp_path / "registry" / "seat_d.json").write_text(json.dumps({"coupler": "mailbox"}))
    with pytest.raises(RegistryError, match="name"):
        load_cards(tmp_path)


def test_load_cards_rejects_empty_name(tmp_path):
    _write_card(tmp_path, "seat_d")
    (tmp_path / "registry" / "seat_d.json").write_text(json.dumps({"name": "  "}))
    with pytest.raises(RegistryError):
        load_cards(tmp_path)


def test_load_cards_rejects_non_list_capabilities(tmp_path):
    _write_card(tmp_path, "seat_d", capabilities="post")
    with pytest.raises(RegistryError, match="capabilities"):
        load_cards(tmp_path)


def test_load_cards_rejects_non_dict_payload(tmp_path):
    reg = tmp_path / "registry"
    reg.mkdir()
    (reg / "seat_d.json").write_text(json.dumps(["not", "a", "dict"]))
    with pytest.raises(RegistryError, match="JSON object"):
        load_cards(tmp_path)


def test_load_cards_rejects_bad_host_and_holons(tmp_path):
    _write_card(tmp_path, "seat_d", host=42)
    with pytest.raises(RegistryError, match="host"):
        load_cards(tmp_path)
    _write_card(tmp_path, "seat_d", holons=[1, 2])
    with pytest.raises(RegistryError, match="holons"):
        load_cards(tmp_path)


def test_load_cards_rejects_non_string_parent_holon(tmp_path):
    _write_card(tmp_path, "seat_d", parent_holon=123)
    with pytest.raises(RegistryError, match="parent_holon"):
        load_cards(tmp_path)


def test_load_cards_rejects_non_list_holons(tmp_path):
    _write_card(tmp_path, "seat_d", holons="x")
    with pytest.raises(RegistryError, match="holons"):
        load_cards(tmp_path)


def test_shim_registry_and_core_loader_agree(tmp_path):
    _write_card(tmp_path, "seat_d")
    reg = Registry()
    for card in load_cards(tmp_path):
        reg.register(card)
    assert reg.get("seat_d").name == "seat_d"
    assert reg.all()[0].coupler.value == "mailbox"
