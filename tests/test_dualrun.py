"""DUALLANE-001 acceptance tests — dual-run mirror + reconcile (L1 ↔ fabric).

All I/O via tmp_path (substrate/station test precedent). The mirror clock is
injected (fixed _T0) so window joins are deterministic across run dates.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from holon.console.cli import app
from holon.core.adapter import CouplerType
from holon.core.registry import load_cards
from holon.dualrun.mirror import (
    BridgeMirror,
    DualrunError,
    _DATE_PREFIX,
    _window_date,
    rolling_months,
    sha256_file,
)
from holon.dualrun.reconcile import MISMATCH_CLASSES, ReconcileError, Reconciler
from holon.substrate.events import Event, SubstrateError
from holon.substrate.fabric import Fabric
from holon.substrate.inbox import write_message

cli = CliRunner()

_T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
_DAY = "2026-10-10"


def _now() -> str:
    return _T0.isoformat()


def _fabric(tmp_path: Path) -> tuple[Fabric, Path]:
    repo = tmp_path / "fab"
    fab = Fabric(repo)
    fab.init()
    return fab, repo


def _bridge(tmp_path: Path, *specs: tuple[str, str, str]) -> Path:
    """Fixture bridge root; spec = (seat, from_seat, topic) → one dated file."""
    root = tmp_path / "bridge"
    for seat, sender, topic in specs:
        write_message(
            root, seat, topic, f"body for {topic}\n", ts=f"{_DAY}_0800", from_seat=sender
        )
    return root


def _mirror(fab: Fabric, bridge: Path, **kwargs) -> BridgeMirror:
    lines: list[str] = []
    params = {
        "pattern": "to-*/*",
        "settle": 0.0,
        "stability": 0.0,
        "emit": lines.append,
        "now": _now,
    }
    params.update(kwargs)
    m = BridgeMirror(fab, bridge, **params)  # type: ignore[arg-type]
    return m


def _mirror_events(fab: Fabric) -> list[Event]:
    return [ev for ev in fab.read_since("0001-01-01T00:00:00+00:00")
            if ev.kind == "bridge-mirror"]


def _snapshot(root: Path) -> dict[str, tuple[str, int, int]]:
    """Byte-level + metadata snapshot: relpath → (sha256, mode, mtime_ns)."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            st = path.stat()
            out[rel] = (hashlib.sha256(path.read_bytes()).hexdigest(), st.st_mode, st.st_mtime_ns)
        else:
            out[rel + "/"] = ("dir", path.stat().st_mode, path.stat().st_mtime_ns)
    return out


# -- §5.1 mirror: one event per file, payload-by-reference, idempotent --------


def test_mirror_one_event_per_file_payload_and_cause(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(
        tmp_path,
        ("seat_c", "seat_a", "task-8015"),
        ("seat_d", "seat_b", "digest-drop"),
    )
    result = _mirror(fab, bridge).sweep()

    assert sorted(result.mirrored) == [
        "to-seat_c/2026-10-10_0800_seat_a-task-8015.md",
        "to-seat_d/2026-10-10_0800_seat_b-digest-drop.md",
    ]
    events = _mirror_events(fab)
    assert len(events) == 2  # one per file
    for ev in events:
        bridge_id = ev.payload["path"]
        file_sha = sha256_file(bridge / bridge_id)
        assert ev.kind == "bridge-mirror"
        assert ev.actor == "dualrun"  # Q1: never impersonates a real seat
        assert ev.payload["sha256"] == file_sha  # payload-by-reference hash
        assert ev.payload["to"] == bridge_id.split("/")[0][3:]
        assert ev.payload["size"] == (bridge / bridge_id).stat().st_size
        assert ev.meta["cause"] == bridge_id  # traceability: bridge → fabric
        assert ev.ts == _now()


def test_mirror_rerun_mirrors_nothing(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"), ("seat_c", "seat_a", "task-2"))
    m = _mirror(fab, bridge)
    m.sweep()
    before = _snapshot(bridge)

    again = m.sweep()
    assert again.mirrored == []
    assert again.skipped == 2
    assert _mirror_events(fab).__len__() == 2  # dedup ledger = the fabric
    assert _snapshot(bridge) == before


def test_mirror_stale_refuses_remirror(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    m = _mirror(fab, bridge)
    m.sweep()
    (bridge / "to-seat_c/2026-10-10_0800_seat_a-task-1.md").write_text("tampered body\n")

    result = m.sweep()
    assert result.stale == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    assert len(_mirror_events(fab)) == 1  # never silently re-mirrored


def test_mirror_pattern_filters_traffic_class(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"), ("seat_d", "seat_a", "task-2"))
    result = _mirror(fab, bridge, pattern="to-seat_c/20*").sweep()

    assert result.mirrored == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    assert all(e.payload["to"] == "seat_c" for e in _mirror_events(fab))


def test_mirror_settle_defers_fresh_files(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    result = _mirror(fab, bridge, settle=3600.0).sweep()  # everything "fresh"

    assert result.mirrored == []
    assert result.pending == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    assert _mirror_events(fab) == []


def test_mirror_stability_guard_defers_moving_content(tmp_path) -> None:
    """§B stability guard — hash → wait ≥2s → hash again before anchoring.

    2026-10-21 incident shape: the producer (syncthing) keeps writing during
    the stability window; a half-written file must NOT be anchored, and the
    settled content must anchor exactly once on a later sweep.
    """
    fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    target = bridge / "to-seat_c/2026-10-10_0800_seat_a-task-1.md"
    original = target.read_bytes()

    waits: list[float] = []
    wrote = False

    def producer_still_writing(seconds: float) -> None:
        nonlocal wrote
        waits.append(seconds)
        if not wrote:  # first guard window: producer appends a tail mid-flight
            wrote = True
            target.write_bytes(original + b"tail written mid-window\n")

    lines: list[str] = []
    m = BridgeMirror(
        fab, bridge, pattern="to-*/*", settle=0.0, emit=lines.append, now=_now,
        stability=2.0, sleep=producer_still_writing,
    )
    r1 = m.sweep()
    assert r1.mirrored == []
    assert r1.unstable == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    assert _mirror_events(fab) == []  # moving content is never anchored
    assert any(ln.startswith("deferred-unstable ") for ln in lines)
    assert waits and min(waits) >= 2.0  # the two hashes are ≥2s apart

    # producer finished: next sweep anchors the settled content exactly once
    r2 = m.sweep()
    assert r2.unstable == []
    assert r2.mirrored == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    events = _mirror_events(fab)
    assert len(events) == 1  # no 10ms double anchor (574B→610B incident)
    assert events[0].payload["sha256"] == sha256_file(target)
    assert events[0].payload["size"] == target.stat().st_size
    # rolling state accounts the deferral
    state = json.loads((repo / "registry" / "dualrun" / "state.json").read_text())
    assert state["by_day"][_DAY]["unstable"] == 1


# -- §5.2 reconcile: clean zero / injected mismatch classes ---------------------


def test_reconcile_clean_mirror_zero_mismatches(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"), ("seat_d", "seat_b", "note-9"))
    _mirror(fab, bridge).sweep()

    report = Reconciler(bridge, fab).reconcile(_DAY)
    assert report.clean
    assert report.counts == {
        "bridge_files": 2,
        "mirror_events": 2,
        "pairs": 2,
        "BRIDGE_ONLY": 0,
        "FABRIC_ONLY": 0,
        "HASH_MISMATCH": 0,
        "content_change": 0,
    }
    report_path = repo / "registry" / "dualrun" / f"report-{_DAY}.json"
    assert report_path.is_file()
    assert json.loads(report_path.read_text())["clean"] is True


def test_reconcile_injected_mismatch_classes(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    # to-seat_c/task-1 mirrors normally; to-seat_c/task-2 is never mirrored.
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"), ("seat_c", "seat_a", "task-2"))
    _mirror(fab, bridge, pattern="to-seat_c/2026-10-10_0800_seat_a-task-1*").sweep()

    # (a) tamper the mirrored event's payload hash → HASH_MISMATCH
    event_file = next((repo / "events").rglob("*.json"))
    data = json.loads(event_file.read_text())
    data["payload"]["sha256"] = "b" * 64
    event_file.write_text(json.dumps(data))

    # (b) phantom event with no bridge file → FABRIC_ONLY
    fab.append(
        Event(
            actor="dualrun",
            kind="bridge-mirror",
            ts=_now(),
            payload={"to": "seat_c", "path": "to-seat_c/2026-10-10_0759_seat_a-ghost.md",
                     "sha256": "c" * 64, "size": 1},
            meta={"cause": "to-seat_c/2026-10-10_0759_seat_a-ghost.md", "source": "l1-bridge"},
        )
    )
    # (c) unmirrored bridge file (task-2) → BRIDGE_ONLY

    report = Reconciler(bridge, fab).reconcile(_DAY)
    classes = {m.cls for m in report.mismatches}
    assert classes == set(MISMATCH_CLASSES)
    by_cls = {}
    for m in report.mismatches:
        by_cls.setdefault(m.cls, []).append(m.bridge_id)
    assert by_cls["BRIDGE_ONLY"] == ["to-seat_c/2026-10-10_0800_seat_a-task-2.md"]
    assert by_cls["FABRIC_ONLY"] == ["to-seat_c/2026-10-10_0759_seat_a-ghost.md"]
    assert by_cls["HASH_MISMATCH"] == ["to-seat_c/2026-10-10_0800_seat_a-task-1.md"]
    assert report.counts["BRIDGE_ONLY"] == 1
    assert report.counts["FABRIC_ONLY"] == 1
    assert report.counts["HASH_MISMATCH"] == 1


def test_reconcile_content_change_vs_delivery_gap_taxonomy(tmp_path) -> None:
    """§A taxonomy — paired-but-different content is explicitly content_change.

    content_change: bridge file AND its fabric anchor both exist, but the
    bridge sha256 ≠ the path's latest anchor sha256 (content differs from
    the latest anchor). Delivery gaps (missed mirror / phantom) stay
    independent classes.
    """
    fab, repo = _fabric(tmp_path)
    # task-1 mirrors normally; task-2 is never mirrored (delivery gap)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"), ("seat_c", "seat_a", "task-2"))
    _mirror(fab, bridge, pattern="to-seat_c/2026-10-10_0800_seat_a-task-1*").sweep()

    # content differs from latest anchor: both sides exist, content moved
    target = bridge / "to-seat_c/2026-10-10_0800_seat_a-task-1.md"
    target.write_text("modified after anchoring\n")

    report = Reconciler(bridge, fab).reconcile(_DAY)
    by_cls = {m.cls: m for m in report.mismatches}
    assert set(by_cls) == {"HASH_MISMATCH", "BRIDGE_ONLY"}  # no conflation
    assert by_cls["HASH_MISMATCH"].category == "content_change"
    assert by_cls["BRIDGE_ONLY"].category == "delivery_gap"
    assert report.counts["HASH_MISMATCH"] == 1  # legacy key unchanged
    assert report.counts["content_change"] == 1  # new explicit key

    # C2.1 NB-1/NB-2: detail VALUE byte-identical to the legacy form — no
    # taxonomy prefix, no directional claim (category is a structured field)
    m_detail = by_cls["HASH_MISMATCH"].detail
    mm = re.fullmatch(r"event sha ([0-9a-f]{12})… != file sha ([0-9a-f]{12})…", m_detail)
    assert mm, m_detail
    assert mm.group(2) == hashlib.sha256(target.read_bytes()).hexdigest()[:12]

    data = json.loads(
        (repo / "registry" / "dualrun" / f"report-{_DAY}.json").read_text()
    )
    cats = {m["class"]: m["category"] for m in data["mismatches"]}
    assert cats["HASH_MISMATCH"] == "content_change"
    assert cats["BRIDGE_ONLY"] == "delivery_gap"
    assert data["counts"]["content_change"] == 1
    assert data["by_seat"]["seat_c"]["content_change"] == 1
    assert "CONTENT_CHANGE" in report.render_table()  # summary distinguishes


def test_mirror_rejects_negative_stability(tmp_path) -> None:
    """C2.1 NB-8 — negative stability errors; 0 stays a valid explicit disable."""
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    with pytest.raises(DualrunError, match="stability"):
        BridgeMirror(fab, bridge, stability=-1.0)
    BridgeMirror(fab, bridge, stability=0.0)  # explicit disable stays legal


def test_mirror_cli_negative_stability_exits_2(tmp_path) -> None:
    """C2.1 NB-8 CLI surface — `--stability -1` errors loudly (exit code 2)."""
    _fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    res = cli.invoke(
        app,
        [
            "dualrun", "mirror",
            "--fabric", str(repo),
            "--bridge", str(bridge),
            "--stability", "-1",
            "--once",
        ],
    )
    assert res.exit_code == 2
    assert "stability must be >= 0" in res.output


def test_reconcile_deleted_bridge_file_is_fabric_only(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    _mirror(fab, bridge).sweep()
    (bridge / "to-seat_c/2026-10-10_0800_seat_a-task-1.md").unlink()

    report = Reconciler(bridge, fab).reconcile(_DAY)
    assert [m.cls for m in report.mismatches] == ["FABRIC_ONLY"]


# -- §5.3 bridge dir is byte-identical before/after mirror (read-only proof) ---


def test_bridge_dir_byte_identical_after_mirror(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(
        tmp_path,
        ("seat_c", "seat_a", "task-1"),
        ("seat_d", "seat_b", "note-2"),
        ("principal", "seat_c", "digest-3"),
    )
    before = _snapshot(bridge)

    m = _mirror(fab, bridge)
    m.sweep()   # mirrors
    m.sweep()   # idempotent re-run
    Reconciler(bridge, fab).reconcile(_DAY)  # reconcile reads too — prove it

    assert _snapshot(bridge) == before  # bytes, modes AND mtimes untouched


# -- event schema: bridge-mirror payload validation -----------------------------


def test_event_schema_bridge_mirror_payload() -> None:
    good = {"to": "seat_c", "path": "to-seat_c/x.md", "sha256": "a" * 64}
    Event(actor="dualrun", kind="bridge-mirror", payload=good)  # accepts valid

    for bad in (
        {"path": "to-seat_c/x.md", "sha256": "a" * 64},                     # no to
        {"to": "seat_c", "sha256": "a" * 64},                               # no path
        {"to": "seat_c", "path": "to-seat_c/x.md", "sha256": "deadbeef"},    # bad sha
    ):
        with pytest.raises(SubstrateError):
            Event(actor="dualrun", kind="bridge-mirror", payload=bad)


# -- registry: dedicated dualrun utility seat card (Q1) --------------------------


def test_dualrun_utility_seat_card_loads() -> None:
    cards = {c.name: c for c in load_cards(Path(__file__).resolve().parents[1])}
    assert "dualrun" in cards
    assert cards["dualrun"].coupler is CouplerType.FILE
    assert "bridge-mirror" in cards["dualrun"].capabilities


# -- CLI smoke: mirror --once + reconcile through the console app ---------------


def test_cli_mirror_once_and_reconcile(tmp_path) -> None:
    _fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    # rewrite with today's stamp so both lanes share the window date
    for f in (bridge / "to-seat_c").glob("*.md"):
        f.rename(f.with_name(f.name.replace(_DAY, today)))

    r1 = cli.invoke(app, [
        "dualrun", "mirror", "--bridge", str(bridge), "--fabric", str(repo),
        "--pattern", "to-seat_c/*", "--once", "--settle", "0",
    ])
    assert r1.exit_code == 0, r1.output
    assert "MIRROR to-seat_c/" in r1.output

    r2 = cli.invoke(app, [
        "dualrun", "mirror", "--bridge", str(bridge), "--fabric", str(repo),
        "--pattern", "to-seat_c/*", "--once", "--settle", "0",
    ])
    assert r2.exit_code == 0, r2.output
    assert "mirrored=0 skipped=1" in r2.output  # re-run mirrors zero

    r3 = cli.invoke(app, [
        "dualrun", "reconcile", "--bridge", str(bridge), "--fabric", str(repo),
        "--pattern", "to-seat_c/*", "--date", today,
    ])
    assert r3.exit_code == 0, r3.output
    assert "clean: yes" in r3.output
    assert (repo / "registry" / "dualrun" / f"report-{today}.json").is_file()


def test_cli_reconcile_strict_exits_nonzero_on_mismatch(tmp_path) -> None:
    _fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))  # never mirrored

    r = cli.invoke(app, [
        "dualrun", "reconcile", "--bridge", str(bridge), "--fabric", str(repo),
        "--pattern", "to-seat_c/*", "--date", _DAY, "--strict",
    ])
    assert r.exit_code == 1
    assert "BRIDGE_ONLY" in r.output


# -- §5 MIRROR-ROLL-001: --rolling-months N dynamic window ---------------------


def _roll_bridge(tmp_path: Path, *specs: tuple[str, str]) -> Path:
    """Bridge root with explicit ``YYYY-MM-DD_HHMM`` stamps: one seat_c file each."""
    root = tmp_path / "bridge"
    for ts, topic in specs:
        write_message(root, "seat_c", topic, f"body {topic}\n", ts=ts)
    return root


def test_rolling_months_cross_year_boundary(tmp_path) -> None:
    """N=3 from Jan spans Dec and Nov of the prior year (calendar, not day math)."""
    assert rolling_months(3, datetime(2027, 1, 15, tzinfo=UTC)) == [
        "2026-11", "2026-12", "2027-01",
    ]
    assert rolling_months(3, datetime(2026, 12, 31, tzinfo=UTC)) == [
        "2026-10", "2026-11", "2026-12",
    ]

    fab, _repo = _fabric(tmp_path)
    root = _roll_bridge(
        tmp_path,
        ("2026-12-15_0800", "dec"),
        ("2027-01-03_0800", "jan"),
        ("2026-10-20_0800", "oct"),
    )
    m = _mirror(fab, root, rolling_months_n=3, now=lambda: "2027-01-15T12:00:00+00:00")
    result = m.sweep()

    assert sorted(result.mirrored) == [
        "to-seat_c/2026-12-15_0800_seat_c-dec.md",
        "to-seat_c/2027-01-03_0800_seat_c-jan.md",
    ]
    # 2026-10 falls outside [Nov, Dec, Jan] and never enters the surface
    assert {e.payload["path"] for e in _mirror_events(fab)} == {
        "to-seat_c/2026-12-15_0800_seat_c-dec.md",
        "to-seat_c/2027-01-03_0800_seat_c-jan.md",
    }


def test_rolling_months_n1_current_month(tmp_path) -> None:
    """N=1 is exactly the current calendar month."""
    assert rolling_months(1, datetime(2026, 12, 5, tzinfo=UTC)) == ["2026-12"]

    fab, _repo = _fabric(tmp_path)
    root = _roll_bridge(
        tmp_path,
        ("2026-12-15_0800", "dec"),
        ("2026-11-30_0800", "nov"),
    )
    m = _mirror(fab, root, rolling_months_n=1, now=lambda: "2026-12-05T12:00:00+00:00")
    result = m.sweep()

    assert result.mirrored == ["to-seat_c/2026-12-15_0800_seat_c-dec.md"]
    assert [e.payload["path"] for e in _mirror_events(fab)] == [
        "to-seat_c/2026-12-15_0800_seat_c-dec.md",
    ]


def test_rolling_months_calendar_arithmetic_not_day_subtraction() -> None:
    """Short months are calendar months — a day-subtraction bug would leak here."""
    # Jan 31 + N=1 must stay [2026-01], not roll 31 days back into December.
    assert rolling_months(1, datetime(2026, 1, 31, tzinfo=UTC)) == ["2026-01"]
    # N=3 from early March crosses February cleanly (28-day month).
    assert rolling_months(3, datetime(2026, 3, 1, tzinfo=UTC)) == [
        "2026-01", "2026-02", "2026-03",
    ]
    # Leap-year February: N=1 on 2028-02-29 stays in Feb.
    assert rolling_months(1, datetime(2028, 2, 29, tzinfo=UTC)) == ["2028-02"]


def test_rolling_months_idempotent_when_old_month_rolls_out(tmp_path) -> None:
    """Anchored files that roll out of the window are never rescanned or recounted."""
    fab, _repo = _fabric(tmp_path)
    root = _roll_bridge(
        tmp_path,
        ("2026-10-20_0800", "oct"),
        ("2026-11-20_0800", "nov"),
        ("2026-12-20_0800", "dec"),
    )
    clock = {"ts": "2026-12-15T12:00:00+00:00"}
    m = _mirror(fab, root, rolling_months_n=3, now=lambda: clock["ts"])
    r1 = m.sweep()
    assert sorted(r1.mirrored) == [
        "to-seat_c/2026-10-20_0800_seat_c-oct.md",
        "to-seat_c/2026-11-20_0800_seat_c-nov.md",
        "to-seat_c/2026-12-20_0800_seat_c-dec.md",
    ]
    ledger_before = sorted(
        (e.payload["path"], e.payload["sha256"]) for e in _mirror_events(fab)
    )

    # window rolls to [Nov, Dec, Jan]: the anchored Oct file falls out
    clock["ts"] = "2027-01-15T12:00:00+00:00"
    r2 = m.sweep()

    assert r2.mirrored == []
    assert r2.skipped == 2  # Nov + Dec still in-window, already anchored
    assert r2.total_seen == 2  # Oct never enters the surface: no count for it
    assert r2.stale == [] and r2.pending == [] and r2.unstable == []
    assert sorted(
        (e.payload["path"], e.payload["sha256"]) for e in _mirror_events(fab)
    ) == ledger_before  # ledger unchanged: the Oct anchor is untouched
    assert len(_mirror_events(fab)) == 3


def test_mirror_rejects_nonpositive_rolling_months(tmp_path) -> None:
    """NB-8 fail-loud: rolling_months <= 0 is rejected at construction."""
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    for bad in (0, -1):
        with pytest.raises(DualrunError, match="rolling-months must be >= 1"):
            BridgeMirror(fab, bridge, rolling_months_n=bad)


def test_cli_rolling_months_and_pattern_mutually_exclusive(tmp_path) -> None:
    """Q1b=err: giving both --rolling-months and --pattern exits 2."""
    _fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    res = cli.invoke(app, [
        "dualrun", "mirror", "--fabric", str(repo), "--bridge", str(bridge),
        "--rolling-months", "3", "--pattern", "to-seat_c/*", "--once",
    ])
    assert res.exit_code == 2
    assert "mutually exclusive" in res.output


@pytest.mark.parametrize("n", ["0", "-1", "-3"])
def test_cli_rolling_months_nonpositive_exits_2(tmp_path, n) -> None:
    """N<=0 (zero and negative) exits 2, never a silent empty window."""
    _fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    res = cli.invoke(app, [
        "dualrun", "mirror", "--fabric", str(repo), "--bridge", str(bridge),
        "--rolling-months", n, "--once",
    ])
    assert res.exit_code == 2
    assert "rolling-months must be >= 1" in res.output


def test_cli_mirror_help_lists_rolling_months() -> None:
    """`--help` documents the flag and its mutual exclusion with --pattern.

    Asserted on ANSI-stripped text. rich styles each hyphen-separated fragment
    of an option name separately (`-` / `-rolling` / `-months`), so the raw
    output carries no literal `--rolling-months` once styling is emitted — CI
    sets GITHUB_ACTIONS, which makes typer force a terminal and paint escapes.
    The flag is matched with whitespace removed, so a fold at the console
    width cannot split the name either.
    """
    res = cli.invoke(app, ["dualrun", "mirror", "--help"])
    assert res.exit_code == 0
    plain = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", res.output)
    assert "--rolling-months" in "".join(plain.split())
    assert "Mutually exclusive" in " ".join(plain.split())


# -- MIRROR-ROLL-001 §5b: rolling window excludes prefix-less files (G2 5b) ----


def _no_prefix_bridge(tmp_path: Path) -> Path:
    """Bridge root with one dated file + two prefix-less files (archive case)."""
    root = tmp_path / "bridge"
    write_message(root, "seat_c", "ok", "body ok\n", ts="2026-12-15_0800")
    (root / "to-seat_c" / "zz-ARCHIVED-2026-09-26_x.md").write_text("archive\n")
    (root / "to-seat_c" / "ACTIVE-2026-11-28_x.md").write_text("active\n")
    return root


def test_rolling_months_excludes_no_date_prefix_files(tmp_path) -> None:
    """G2 5b — a file with no line-leading date prefix has no calendar month.

    Rolling mode excludes it from the scan surface (never bucketed by mtime,
    which caused the 866-file archive backfill), but records it so the drop
    is observable — never silent.
    """
    fab, _repo = _fabric(tmp_path)
    root = _no_prefix_bridge(tmp_path)

    lines: list[str] = []
    m = BridgeMirror(
        fab, root, pattern="to-*/*", settle=0.0, stability=0.0,
        emit=lines.append, now=lambda: "2026-12-20T12:00:00+00:00",
        rolling_months_n=3,
    )
    result = m.sweep()

    # the dated file is in-window and mirrored; the two prefix-less files are not
    assert result.mirrored == ["to-seat_c/2026-12-15_0800_seat_c-ok.md"]
    assert sorted(result.no_date_prefix) == [
        "to-seat_c/ACTIVE-2026-11-28_x.md",
        "to-seat_c/zz-ARCHIVED-2026-09-26_x.md",
    ]
    # total_seen counts only in-surface files (the two excluded ones are absent)
    assert result.total_seen == 1
    assert [e.payload["path"] for e in _mirror_events(fab)] == [
        "to-seat_c/2026-12-15_0800_seat_c-ok.md",
    ]
    # observable: the exclusion is logged, not silent
    assert any(ln.startswith("excluded-no-date-prefix 2") for ln in lines)
    # the log line must stay a count: listing every path appends ~220MB/day to
    # mirror.log (1058 prefix-less files x 2880 sweeps/day). The paths remain
    # reachable via result.no_date_prefix.
    excluded_lines = [ln for ln in lines if ln.startswith("excluded-no-date-prefix")]
    assert all("/" not in ln for ln in excluded_lines), excluded_lines


def test_rolling_months_no_date_prefix_excluded_from_surface(tmp_path) -> None:
    """The prefix-less files are excluded before the settle window, not deferred."""
    fab, _repo = _fabric(tmp_path)
    root = _no_prefix_bridge(tmp_path)
    m = _mirror(fab, root, rolling_months_n=3, now=lambda: "2026-12-20T12:00:00+00:00")
    result = m.sweep()

    assert result.mirrored == ["to-seat_c/2026-12-15_0800_seat_c-ok.md"]
    assert result.pending == []  # excluded, never parked in the settle window
    assert result.no_date_prefix  # recorded, not dropped silently


def test_pattern_mode_mirrors_no_date_prefix_files(tmp_path) -> None:
    """--pattern is a literal glob: no date judgment, prefix-less files flow."""
    fab, _repo = _fabric(tmp_path)
    root = tmp_path / "bridge"
    (root / "to-seat_c").mkdir(parents=True)
    (root / "to-seat_c" / "zz-ARCHIVED-2026-09-26_x.md").write_text("archive\n")

    result = _mirror(fab, root, pattern="to-seat_c/zz-*").sweep()

    assert result.mirrored == ["to-seat_c/zz-ARCHIVED-2026-09-26_x.md"]
    assert result.no_date_prefix == []  # no date-based exclusion in pattern mode
    assert result.total_seen == 1


def test_window_date_keeps_mtime_fallback_for_no_prefix(tmp_path) -> None:
    """_window_date (reconcile's report-date authority) keeps its mtime fallback.

    The strict rolling window is mirror-only; this shared helper must still
    report a date for a prefix-less file, so reconcile stays unaffected.
    """
    f = tmp_path / "to-seat_c" / "zz-ARCHIVED-2026-09-26_x.md"
    f.parent.mkdir(parents=True)
    f.write_text("archive\n")
    stamp = datetime(2026, 9, 26, 12, 0, tzinfo=UTC).timestamp()
    os.utime(f, (stamp, stamp))

    assert _window_date(f) == "2026-09-26"  # mtime fallback, not None/raise


def test_rolling_months_13_spans_full_year_plus_one() -> None:
    """seat_d G2 leftover: N=13 yields 13 distinct months, oldest-first."""
    months = rolling_months(13, datetime(2027, 1, 15, tzinfo=UTC))
    assert months == [
        "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06",
        "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12",
        "2027-01",
    ]
    assert len(months) == len(set(months)) == 13


# -- MIRROR-ROLL-001 §5c: `_HHMx` time variant (historical L1 form) -------------


def test_date_prefix_accepts_hhmx_variant(tmp_path) -> None:
    """`_HHMx` (final minute digit written as ``x``) is a legal time prefix.

    The prefix is the report-date authority, so `_window_date` must return the
    prefix date even when the file's mtime points at a different day.
    """
    assert _DATE_PREFIX.match("2026-11-09_232x_k.md") is not None

    f = tmp_path / "to-seat_c" / "2026-11-09_232x_k.md"
    f.parent.mkdir(parents=True)
    f.write_text("body\n")
    # mtime deliberately disagrees with the prefix: prefix must win, not mtime
    stamp = datetime(2026, 1, 1, 12, 0, tzinfo=UTC).timestamp()
    os.utime(f, (stamp, stamp))
    assert _window_date(f) == "2026-11-09"


def test_date_prefix_still_matches_four_digit_time() -> None:
    """Original ``_HHMM`` four-digit form still matches (no regression)."""
    assert _DATE_PREFIX.match("2026-12-05_2103_m.md") is not None


def test_date_prefix_rejects_archive_and_active_prefixes() -> None:
    """Red line — `zz-ARCHIVED-*` and `ACTIVE-*` must still NOT match."""
    assert _DATE_PREFIX.match("zz-ARCHIVED-2026-09-26_x.md") is None
    assert _DATE_PREFIX.match("ACTIVE-2026-11-28_x.md") is None


@pytest.mark.parametrize(
    ("name", "matches"),
    [
        ("2026-11-09_232x_k.md", True),         # NNNx variant
        ("2026-12-05_2103_m.md", True),         # NNNN original
        ("zz-ARCHIVED-2026-09-26_x.md", False),  # archive stays excluded
        ("ACTIVE-2026-11-28_x.md", False),       # date not line-leading
        ("2026-11-09_23xx_k.md", False),         # x in 3rd position
        ("2026-11-09_2x3x_k.md", False),         # multiple x
        ("2026-11-09_232_k.md", False),          # only 3 digits
        ("2026-11-09_23255_k.md", False),        # 5 digits
    ],
)
def test_date_prefix_boundary_table(name, matches) -> None:
    """Boundary table — the ``x`` is legal only in the 4th (final) position."""
    assert (_DATE_PREFIX.match(name) is not None) is matches


def test_rolling_months_mirrors_hhmx_variant(tmp_path) -> None:
    """Rolling mode: a `_HHMx` file inside the window is mirrored, not excluded."""
    fab, _repo = _fabric(tmp_path)
    root = tmp_path / "bridge"
    (root / "to-seat_c").mkdir(parents=True)
    (root / "to-seat_c" / "2026-12-05_210x_seat_c-hhmx.md").write_text("body hhmx\n")

    lines: list[str] = []
    m = BridgeMirror(
        fab, root, pattern="to-*/*", settle=0.0, stability=0.0,
        emit=lines.append, now=lambda: "2026-12-20T12:00:00+00:00",
        rolling_months_n=3,
    )
    result = m.sweep()

    assert result.mirrored == ["to-seat_c/2026-12-05_210x_seat_c-hhmx.md"]
    assert result.no_date_prefix == []  # recognized, so NOT "no date prefix"
    assert [e.payload["path"] for e in _mirror_events(fab)] == [
        "to-seat_c/2026-12-05_210x_seat_c-hhmx.md",
    ]


def test_rolling_months_still_excludes_archive_prefix(tmp_path) -> None:
    """Rolling mode: `zz-ARCHIVED-*` is still excluded and recorded, never mirrored."""
    fab, _repo = _fabric(tmp_path)
    root = tmp_path / "bridge"
    (root / "to-seat_c").mkdir(parents=True)
    (root / "to-seat_c" / "zz-ARCHIVED-2026-09-26_x.md").write_text("archive\n")

    result = _mirror(fab, root, rolling_months_n=3, now=lambda: "2026-12-20T12:00:00+00:00").sweep()

    assert result.mirrored == []
    assert result.no_date_prefix == ["to-seat_c/zz-ARCHIVED-2026-09-26_x.md"]
    assert _mirror_events(fab) == []


# -- future-date counting + deep backtrack --------


def test_rolling_months_deep_backtrack_wraps_two_years() -> None:
    """N=25 exercises the multi-wrap branch (``while m <= 0`` loops twice).

    N=13 (tested above) wraps once; the window arithmetic must also
    hold when the backtrack crosses two year boundaries, including from a
    mid-year anchor. Pure-function invariant: contiguous, oldest-first,
    ending at ``now``'s month, no duplicates.
    """
    months = rolling_months(25, datetime(2027, 1, 15, tzinfo=UTC))
    assert months == (
        [f"2025-{m:02d}" for m in range(1, 13)]
        + [f"2026-{m:02d}" for m in range(1, 13)]
        + ["2027-01"]
    )
    assert len(months) == len(set(months)) == 25

    mid_year = rolling_months(25, datetime(2026, 6, 10, tzinfo=UTC))
    assert mid_year[0] == "2024-06"
    assert mid_year[-1] == "2026-06"
    assert mid_year == sorted(mid_year)
    assert len(mid_year) == len(set(mid_year)) == 25


def test_future_dated_file_never_enters_rolling_surface(tmp_path) -> None:
    """Producer clock-skew guard: a future-month prefix is out-of-window.

    Pinned semantics (future-date counting): a file
    whose ``YYYY-MM-DD_HHMM`` prefix month is AFTER the trailing window
    behaves exactly like a stale out-of-window file — excluded from the scan
    surface, zero events, and NOT recorded in ``no_date_prefix`` (the prefix
    exists; its month simply is not in the window).
    """
    fab, _repo = _fabric(tmp_path)
    root = _roll_bridge(
        tmp_path,
        ("2026-12-15_0800", "now"),
        ("2027-06-01_1200", "future"),
    )
    m = _mirror(fab, root, rolling_months_n=3, now=lambda: "2026-12-15T12:00:00+00:00")
    result = m.sweep()

    assert result.mirrored == ["to-seat_c/2026-12-15_0800_seat_c-now.md"]
    assert result.no_date_prefix == []
    assert result.pending == [] and result.stale == [] and result.unstable == []
    assert result.total_seen == 1  # the future file never enters the surface
    assert {e.payload["path"] for e in _mirror_events(fab)} == {
        "to-seat_c/2026-12-15_0800_seat_c-now.md",
    }


def test_future_dated_file_reconcile_counting(tmp_path) -> None:
    """Reconcile side of future-date counting.

    ``_window_date`` keeps prefix authority for future dates (no mtime
    fallback, no clamping to today). A future-dated bridge file is therefore
    in-window only for its own future report date: today's report stays
    clean, and the future date's report shows BRIDGE_ONLY / delivery_gap
    (the rolling mirror never anchored it) — observable, never silent.
    """
    fab, _repo = _fabric(tmp_path)
    root = _roll_bridge(
        tmp_path,
        ("2026-12-15_0800", "now"),
        ("2027-06-01_1200", "future"),
    )
    future_rel = "to-seat_c/2027-06-01_1200_seat_c-future.md"
    assert _window_date(root / future_rel) == "2027-06-01"

    _mirror(
        fab, root, rolling_months_n=3, now=lambda: "2026-12-15T12:00:00+00:00"
    ).sweep()
    rec = Reconciler(root, fab)

    today = rec.reconcile("2026-12-15")
    assert today.clean
    assert today.counts["bridge_files"] == 1  # future file not in today's window
    assert today.counts["mirror_events"] == 1
    assert today.counts["pairs"] == 1

    future = rec.reconcile("2027-06-01")
    assert not future.clean
    assert future.counts["bridge_files"] == 1
    assert future.counts["mirror_events"] == 0
    assert future.counts["BRIDGE_ONLY"] == 1
    assert future.mismatches[0].bridge_id == future_rel
    assert future.mismatches[0].category == "delivery_gap"


# -- STALE-DRIFT-001 option B: carry-over surface, waivers, per-change signal --

_DRIFT_ID = "to-seat_c/2026-10-10_0800_seat_a-task-1.md"


def _drifted_bridge(tmp_path) -> tuple[Fabric, Path, Path]:
    """Mirror one bridge file, then rewrite it after anchoring (post-anchor drift)."""
    fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    _mirror(fab, bridge).sweep()
    target = bridge / _DRIFT_ID
    target.write_text(target.read_text() + "appended after anchoring\n")
    return fab, repo, bridge


def test_reconcile_unresolved_drift_is_date_independent(tmp_path) -> None:
    """Drift stays on the surface after its own report date has passed."""
    fab, repo, bridge = _drifted_bridge(tmp_path)

    report = Reconciler(bridge, fab).reconcile("2026-10-11")  # not the drift's date
    assert report.clean and report.mismatches == []             # window-scoped verdict

    (entry,) = report.unresolved
    assert entry["bridge_id"] == _DRIFT_ID
    assert entry["anchored_sha256"] != entry["current_sha256"]
    assert entry["current_size"] > 0 and entry["current_mtime"]
    assert entry["anchored_event_id"]

    written = json.loads((repo / "registry" / "dualrun" / "report-2026-10-11.json").read_text())
    assert [u["bridge_id"] for u in written["unresolved"]] == [_DRIFT_ID]
    assert "carry-over drift" in report.render_table()


def test_reconcile_drift_waiver_records_instead_of_hiding(tmp_path) -> None:
    fab, repo, bridge = _drifted_bridge(tmp_path)
    waivers = repo / "registry" / "dualrun" / "waivers.json"
    waivers.parent.mkdir(parents=True, exist_ok=True)
    waivers.write_text(json.dumps(
        {"waivers": [{"bridge_id": _DRIFT_ID, "reason": "accepted immutability"}]}
    ))

    report = Reconciler(bridge, fab).reconcile("2026-10-11")
    assert report.unresolved == []
    (waived,) = report.waived
    assert waived["bridge_id"] == _DRIFT_ID
    assert waived["waiver_reason"] == "accepted immutability"


def test_reconcile_drift_waiver_is_anchor_scoped(tmp_path) -> None:
    """A waiver pinned to another anchor does not silence this drift."""
    fab, repo, bridge = _drifted_bridge(tmp_path)
    waivers = repo / "registry" / "dualrun" / "waivers.json"
    waivers.parent.mkdir(parents=True, exist_ok=True)
    waivers.write_text(json.dumps({"waivers": [
        {"bridge_id": _DRIFT_ID, "reason": "old anchor", "anchored_sha256": "0" * 64}
    ]}))

    report = Reconciler(bridge, fab).reconcile("2026-10-11")
    assert [u["bridge_id"] for u in report.unresolved] == [_DRIFT_ID]
    assert report.waived == []


def test_reconcile_corrupt_waiver_file_fails_loud(tmp_path) -> None:
    fab, repo, bridge = _drifted_bridge(tmp_path)
    waivers = repo / "registry" / "dualrun" / "waivers.json"
    waivers.parent.mkdir(parents=True, exist_ok=True)
    waivers.write_text(json.dumps({"waivers": [{"bridge_id": _DRIFT_ID}]}))  # no reason

    with pytest.raises(ReconcileError, match="corrupt drift waiver"):
        Reconciler(bridge, fab).reconcile("2026-10-11")


def test_mirror_stale_emits_once_per_change(tmp_path) -> None:
    """The per-file stale signal fires once per content change, not every sweep."""
    fab, repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    lines: list[str] = []
    m = _mirror(fab, bridge, emit=lines.append)
    m.sweep()

    target = bridge / _DRIFT_ID
    target.write_text(target.read_text() + "drift 1\n")
    lines.clear()
    r1 = m.sweep()
    assert r1.stale == [_DRIFT_ID]
    assert sum(1 for ln in lines if ln.startswith("stale ")) == 1

    lines.clear()
    m.sweep()  # unchanged content: no repeat
    assert not any(ln.startswith("stale ") for ln in lines)

    target.write_text(target.read_text() + "drift 2\n")
    lines.clear()
    m.sweep()  # a new change re-emits once
    assert sum(1 for ln in lines if ln.startswith("stale ")) == 1

    state = json.loads((repo / "registry" / "dualrun" / "state.json").read_text())
    assert state["stale_seen"] == {_DRIFT_ID: sha256_file(target)}


# -- STALE-DRIFT-001 option A: revision re-anchor (opt-in, default off) ------


def test_revision_reanchor_is_off_by_default(tmp_path) -> None:
    fab, _repo, bridge = _drifted_bridge(tmp_path)

    result = _mirror(fab, bridge).sweep()

    assert result.stale == [_DRIFT_ID]
    assert result.reanchored == []
    assert len(_mirror_events(fab)) == 1        # refusal stays the default
    assert all("revision" not in ev.payload for ev in _mirror_events(fab))


def test_revision_reanchor_converges_and_keeps_the_audit_trail(tmp_path) -> None:
    fab, repo, bridge = _drifted_bridge(tmp_path)
    first = _mirror_events(fab)[0]

    lines: list[str] = []
    result = _mirror(fab, bridge, revision_reanchor=True, emit=lines.append).sweep()

    assert result.reanchored == [_DRIFT_ID]
    assert result.stale == []
    events = _mirror_events(fab)
    assert len(events) == 2                     # append-only: the old anchor stays
    rev = events[-1]
    assert rev.payload["sha256"] == sha256_file(bridge / _DRIFT_ID)
    assert rev.payload["revision"] == 2
    assert rev.payload["supersedes"] == first.id
    assert rev.refs == [first.id]
    assert any(ln.startswith("REANCHOR ") for ln in lines)

    again = _mirror(fab, bridge, revision_reanchor=True).sweep()
    assert again.reanchored == [] and again.stale == []
    assert again.skipped == 1                   # the index now points at the new sha

    report = Reconciler(bridge, fab).reconcile("2026-10-11")
    assert report.unresolved == []              # converged: no carry-over drift
    (sup,) = report.superseded
    assert sup["bridge_id"] == _DRIFT_ID
    assert sup["superseded_event_id"] == first.id
    assert sup["latest_event_id"] == rev.id
    assert sup["latest_revision"] == 2
    assert "superseded anchors" in report.render_table()

    written = json.loads(
        (repo / "registry" / "dualrun" / "report-2026-10-11.json").read_text()
    )
    assert len(written["superseded"]) == 1


def test_revision_reanchor_guarded_by_stability(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    _mirror(fab, bridge).sweep()
    target = bridge / _DRIFT_ID
    original = target.read_bytes()
    target.write_bytes(original + b"drift\n")

    def producer_still_writing(seconds: float) -> None:
        target.write_bytes(original + b"drift\nand more mid-window\n")

    lines: list[str] = []
    m = BridgeMirror(
        fab, bridge, pattern="to-*/*", settle=0.0, emit=lines.append, now=_now,
        stability=2.0, sleep=producer_still_writing, revision_reanchor=True,
    )
    r1 = m.sweep()
    assert r1.reanchored == [] and r1.unstable == [_DRIFT_ID]
    assert len(_mirror_events(fab)) == 1        # moving content is never re-anchored
    assert any(ln.startswith("deferred-unstable ") for ln in lines)

    r2 = m.sweep()                              # settled: exactly one revision event
    assert r2.reanchored == [_DRIFT_ID]
    assert len(_mirror_events(fab)) == 2


def test_revision_reanchor_respects_max_revisions(tmp_path) -> None:
    fab, _repo, bridge = _drifted_bridge(tmp_path)
    lines: list[str] = []
    m = _mirror(fab, bridge, revision_reanchor=True, max_revisions=1, emit=lines.append)

    result = m.sweep()
    assert result.reanchored == []
    assert result.stale == [_DRIFT_ID]          # cap reached: refusal stands
    assert any(ln.startswith("reanchor-cap ") for ln in lines)
    assert len(_mirror_events(fab)) == 1


def test_revision_reanchor_rejects_bad_max_revisions(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    with pytest.raises(DualrunError, match="max-revisions"):
        BridgeMirror(fab, bridge, max_revisions=0)


def test_reconcile_reports_no_superseded_for_single_anchor(tmp_path) -> None:
    fab, _repo = _fabric(tmp_path)
    bridge = _bridge(tmp_path, ("seat_c", "seat_a", "task-1"))
    _mirror(fab, bridge).sweep()

    report = Reconciler(bridge, fab).reconcile(_DAY)
    assert report.superseded == []
    assert "superseded anchors" not in report.render_table()
