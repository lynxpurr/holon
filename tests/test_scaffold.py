import holon
from holon.core.adapter import AgentCard, CouplerType
from holon.core.registry import Registry


def test_version() -> None:
    assert holon.__version__.startswith("0.1")


def test_registry_roundtrip() -> None:
    r = Registry()
    r.register(AgentCard(name="seat_a", coupler=CouplerType.API, host="seat-host"))
    assert r.get("seat_a").coupler is CouplerType.API
    assert r.all()[0].holons == []
