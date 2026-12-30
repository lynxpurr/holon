"""Tests for holon.substrate (SUBSTRATE-001) — all I/O via tmp_path."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from holon.substrate.events import Event, SubstrateError, now_iso
from holon.substrate.fabric import Fabric, FabricInitError
from holon.substrate.inbox import scan_inbox, write_message


def _event(**kw) -> Event:
    defaults = {"actor": "seat_d", "kind": "task", "payload": {"title": "do a thing"}}
    return Event(**{**defaults, **kw})


# -- events ------------------------------------------------------------------


def test_event_defaults_and_roundtrip_dict() -> None:
    ev = _event()
    assert re.fullmatch(r"[0-9a-f-]{36}", ev.id)
    assert ev.ts.endswith("+00:00")
    assert Event.from_dict(ev.to_dict()) == ev


def test_event_kind_validation() -> None:
    with pytest.raises(SubstrateError):
        _event(kind="gossip")


def test_receipt_payload_requires_evidence_lines() -> None:
    with pytest.raises(SubstrateError):
        _event(kind="receipt", payload={})
    ev = _event(kind="receipt", payload={"evidence": ["line1", "line2"]})
    assert ev.payload["evidence"] == ["line1", "line2"]


def test_state_payload_requires_from_to() -> None:
    with pytest.raises(SubstrateError):
        _event(kind="state", payload={"from": "claimed"})
    _event(kind="state", payload={"from": "claimed", "to": "ratified"})


def test_bad_ts_rejected() -> None:
    with pytest.raises(SubstrateError):
        _event(ts="2026-10-06 12:00:00")


# -- fabric ------------------------------------------------------------------


def _git_ok(cwd, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _outer_repo(tmp_path) -> Path:
    """A real outer repository with one commit, to nest other repos inside."""
    outer = tmp_path / "outer-repo"
    outer.mkdir()
    _git_ok(outer, "init", "-q")
    _git_ok(outer, "config", "user.name", "outer-user")
    _git_ok(outer, "config", "user.email", "outer@example.com")
    (outer / "seed.txt").write_text("outer\n")
    _git_ok(outer, "add", "seed.txt")
    _git_ok(outer, "commit", "-q", "-m", "outer seed")
    return outer


def test_init_nested_inside_outer_repo_stays_isolated(tmp_path) -> None:
    outer = _outer_repo(tmp_path)
    outer_log_before = _git_ok(outer, "log", "--format=%H %s")
    outer_config_before = (outer / ".git" / "config").read_bytes()

    nested = outer / "deep" / "nested"
    nested.mkdir(parents=True)
    # Precondition: from `nested`, upward git discovery
    # succeeds and resolves to the OUTER repo's git dir — the old init()
    # would have skipped `git init` and hijacked events into `outer`.
    probe = subprocess.run(
        ["git", "-C", str(nested), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0
    assert Path(probe.stdout.strip()).resolve() == (outer / ".git").resolve()

    fab = Fabric(nested)
    fab.init()
    assert (nested / ".git").is_dir()
    ev = _event()
    fab.append(ev)

    # events live only in the nested repo and replay from it
    assert next((nested / "events").rglob(f"{ev.id}.json")).is_file()
    assert [e.id for e in Fabric(nested).read_since("2000-01-01T00:00:00+00:00")] == [ev.id]

    # outer repo untouched: same log, byte-identical config
    assert _git_ok(outer, "log", "--format=%H %s") == outer_log_before
    assert (outer / ".git" / "config").read_bytes() == outer_config_before


def test_init_refuses_env_redirect_to_foreign_git_dir(tmp_path, monkeypatch) -> None:
    outer = _outer_repo(tmp_path)
    nested = tmp_path / "nested"
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    with pytest.raises(FabricInitError, match="isolation"):
        Fabric(nested).init()
    # no repo was created at `nested` and the outer repo keeps its log
    assert not (nested / ".git").exists()
    assert _git_ok(outer, "log", "--format=%s") == "outer seed"


def test_init_existing_git_dir_idempotent(tmp_path) -> None:
    repo = tmp_path / "repo"
    fab = Fabric(repo)
    fab.init()
    ev = _event()
    fab.append(ev)
    Fabric(repo).init()  # existing .git dir: no-op re-init, no data loss
    assert [e.id for e in Fabric(repo).read_since("2000-01-01T00:00:00+00:00")] == [ev.id]
    assert _git_ok(repo, "config", "user.name") == "holon-substrate"


def test_init_accepts_existing_worktree_git_file(tmp_path) -> None:
    main_repo = _outer_repo(tmp_path)
    wt = tmp_path / "worktree"
    _git_ok(main_repo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    assert (wt / ".git").is_file()  # worktree-style pointer, not a dir
    main_log_before = _git_ok(main_repo, "log", "--format=%H %s")

    fab = Fabric(wt)
    fab.init()  # must proceed as-is, not attempt a re-init
    ev = _event()
    fab.append(ev)
    log = _git_ok(wt, "log", "--format=%s")
    assert f"event: task {ev.id[:8]}" in log
    assert _git_ok(main_repo, "log", "--format=%H %s") == main_log_before


def test_append_read_since_roundtrip(tmp_path) -> None:
    fab = Fabric(tmp_path / "repo")
    fab.init()
    # Fixed, strictly increasing ts. `now_iso()` can return the same value for
    # consecutive events on a low-resolution clock (e.g. Windows + CPython 3.12),
    # and `read_since(ts)` is strictly-greater — see
    # `test_read_since_ts_with_identical_timestamps` for the equal-ts contract.
    e1 = _event(ts="2026-10-06T10:00:00.000000+00:00")
    e2 = _event(kind="claim", refs=[e1.id], ts="2026-10-06T10:00:00.000001+00:00")
    e3 = _event(
        kind="receipt",
        payload={"evidence": ["done"]},
        refs=[e2.id],
        ts="2026-10-06T10:00:00.000002+00:00",
    )
    for ev in (e1, e2, e3):
        fab.append(ev)

    full = fab.read_since(e1.id)
    assert [ev.id for ev in full] == [e2.id, e3.id]
    tail = fab.read_since(e2.id)
    assert [ev.id for ev in tail] == [e3.id]
    by_ts = fab.read_since(e1.ts)
    assert len(by_ts) == 2

    # commit message convention
    log = Fabric(tmp_path / "repo")._git("log", "--format=%s")
    assert f"event: receipt {e3.id[:8]}" in log.splitlines()[0]
    fab.verify()


def test_read_since_ts_with_identical_timestamps(tmp_path) -> None:
    """Equal ts is legal: `verify()` only requires monotonic, not strictly
    increasing. `read_since(ts)` is strictly-greater, so it returns nothing for
    events sharing that ts, while `read_since(id)` still walks the chain."""
    fab = Fabric(tmp_path / "repo")
    fab.init()
    same = "2026-10-06T10:00:00.000000+00:00"
    e1 = _event(ts=same)
    e2 = _event(kind="claim", refs=[e1.id], ts=same)
    fab.append(e1)
    fab.append(e2)

    assert fab.read_since(e1.ts) == []
    assert [ev.id for ev in fab.read_since(e1.id)] == [e2.id]
    fab.verify()


def test_verify_detects_broken_ref(tmp_path) -> None:
    fab = Fabric(tmp_path / "repo")
    fab.init()
    e1 = _event()
    e2 = _event(refs=[e1.id])
    fab.append(e1)
    fab.append(e2)

    # tamper: rewrite e2 to reference a nonexistent event (file edit, no commit)
    path = next((tmp_path / "repo" / "events").rglob(f"{e2.id}.json"))
    data = json.loads(path.read_text())
    data["refs"] = ["00000000-0000-0000-0000-000000000000"]
    path.write_text(json.dumps(data))
    with pytest.raises(SubstrateError, match="missing event"):
        fab.verify()


def test_verify_detects_ts_regression(tmp_path) -> None:
    fab = Fabric(tmp_path)
    fab.init()
    e1 = _event(ts="2026-10-06T10:00:00+00:00")
    e2 = _event(ts="2026-10-05T09:00:00+00:00", refs=[e1.id])
    fab.append(e1)
    fab.append(e2)
    with pytest.raises(SubstrateError, match="monotonic"):
        fab.verify()


def test_append_without_init_fails_clearly(tmp_path) -> None:
    fab = Fabric(tmp_path)
    with pytest.raises(SubstrateError):
        fab.append(_event())


# -- inbox -------------------------------------------------------------------

SAMPLE = """[RECEIPT]
# topic: waybill-42

delivered: 3 crates to seat_d seat
"""


def test_scan_inbox_parses_bridge_naming(tmp_path) -> None:
    write_message(tmp_path, "seat_d", "waybill-42", SAMPLE, is_receipt=True,
                  ts="2026-10-06_0915")
    write_message(tmp_path, "seat_d", "standup", "# standup\n\nall clear\n",
                  ts="2026-10-06_0930")
    write_message(tmp_path, "principal", "digest", "# digest\n", ts="2026-10-05_1800")

    msgs = scan_inbox(tmp_path)
    assert len(msgs) == 3
    first = msgs[0]
    assert first["seat"] == "principal"
    assert first["topic"] == "digest"
    assert first["is_receipt"] is False
    assert first["ts"] == "2026-10-05T18:00:00+00:00"

    receipt = msgs[1]
    assert receipt["seat"] == "seat_d"
    assert receipt["topic"] == "waybill-42"
    assert receipt["is_receipt"] is True
    assert "waybill-42" in str(receipt["title"]) or receipt["title"]


def test_scan_inbox_ignores_foreign_dirs_and_files(tmp_path) -> None:
    write_message(tmp_path, "seat_d", "ok", "hello\n", ts="2026-10-06_0800")
    (tmp_path / "cc-archive").mkdir()
    (tmp_path / "cc-archive" / "2026-10-06_0800_z-ign.md").write_text("x\n")
    (tmp_path / "to-seat_d" / "notes.txt").write_text("skip\n")
    msgs = scan_inbox(tmp_path)
    assert len(msgs) == 1
    assert msgs[0]["topic"] == "ok"


def test_scan_message_bad_filename(tmp_path) -> None:
    bad = tmp_path / "garbage.md"
    bad.write_text("x\n")
    with pytest.raises(ValueError):
        scan_inbox.__globals__["scan_message"](bad)  # direct call on one file


def test_now_iso_and_events_import() -> None:
    assert now_iso().endswith("+00:00")


def test_write_message_same_minute_never_overwrites(tmp_path) -> None:
    p1 = write_message(tmp_path, "seat_d", "ping", "first\n", ts="2026-10-06_1200")
    p2 = write_message(tmp_path, "seat_d", "ping", "second\n", ts="2026-10-06_1200")
    p3 = write_message(tmp_path, "seat_d", "ping", "third\n", ts="2026-10-06_1200")
    assert len({p1, p2, p3}) == 3
    assert p1.name == "2026-10-06_1200_seat_d-ping.md"
    assert p2.name == "2026-10-06_1200_seat_d-ping-1.md"
    assert p3.name == "2026-10-06_1200_seat_d-ping-2.md"
    assert p1.read_text() == "first\n"
    assert p2.read_text() == "second\n"
    assert p3.read_text() == "third\n"
    # suffixed names still parse back through the reader
    msgs = scan_inbox(tmp_path)
    assert [m["topic"] for m in msgs] == ["ping-1", "ping-2", "ping"]


def test_write_message_from_seat_sender_in_filename(tmp_path) -> None:
    p = write_message(
        tmp_path, "seat_d", "hi", "hello\n", is_receipt=True,
        ts="2026-10-06_1300", from_seat="seat_a",
    )
    assert p.parent.name == "to-seat_d"
    assert p.name == "2026-10-06_1300_seat_a-hi.md"
    msg = scan_inbox(tmp_path)[0]
    assert msg["seat"] == "seat_a"
    assert msg["is_receipt"] is True


# -- WAKEGRID-002 C0: escalation kind + payload validation ---------------------


def test_escalation_kind_accepted_by_schema() -> None:
    ev = _event(
        kind="escalation",
        actor="station/seat_d",
        payload={
            "to": "seat_a",
            "refs": ["orig-post-id"],
            "elapsed": 4200,
            "actor": "station/seat_d",
            "pid": 4242,
        },
        refs=["orig-post-id"],
    )
    assert ev.kind == "escalation"
    assert "deadline" not in ev.payload  # structural anti-loop wall


@pytest.mark.parametrize(
    "payload, refs",
    [
        # missing non-empty 'to'
        ({"refs": ["orig"]}, ["orig"]),
        # deadline FORBIDDEN on escalation payloads (structural anti-loop)
        (
            {"to": "seat_a", "deadline": "2026-10-25T00:00:00+00:00", "refs": ["orig"]},
            ["orig"],
        ),
        # originating post must be cited in event refs
        ({"to": "seat_a", "refs": ["orig"]}, []),
        # elapsed, when present, is an int (seconds) — not str, not bool
        ({"to": "seat_a", "elapsed": "soon", "refs": ["orig"]}, ["orig"]),
        ({"to": "seat_a", "elapsed": True, "refs": ["orig"]}, ["orig"]),
        # blank target seat
        ({"to": "  ", "refs": ["orig"]}, ["orig"]),
    ],
)
def test_escalation_payload_rejected(payload: dict, refs: list) -> None:
    with pytest.raises(SubstrateError):
        Event(actor="station/seat_d", kind="escalation", payload=payload, refs=refs)


# -- escalation-refusal kind + payload validation ---------


def test_escalation_refusal_kind_accepted_by_schema() -> None:
    ev = _event(
        kind="escalation-refusal",
        actor="station/seat_d",
        payload={
            "seat": "seat_d",
            "remaining": 0,
            "rearm": "2026-10-10T13:00:00+00:00",
            "actor": "station/seat_d",
            "pid": 4242,
        },
        refs=["orig-post-id"],
    )
    assert ev.kind == "escalation-refusal"
    assert "to" not in ev.payload and "deadline" not in ev.payload


@pytest.mark.parametrize(
    "payload, refs",
    [
        # missing / blank seat
        ({"remaining": 0, "rearm": "2026-10-10T13:00:00+00:00"}, ["orig"]),
        ({"seat": "  ", "remaining": 0, "rearm": "2026-10-10T13:00:00+00:00"}, ["orig"]),
        # remaining must be an int >= 0 (not str, not bool, not negative)
        ({"seat": "seat_d", "remaining": "0", "rearm": "2026-10-10T13:00:00+00:00"}, ["orig"]),
        ({"seat": "seat_d", "remaining": True, "rearm": "2026-10-10T13:00:00+00:00"}, ["orig"]),
        ({"seat": "seat_d", "remaining": -1, "rearm": "2026-10-10T13:00:00+00:00"}, ["orig"]),
        # rearm must be ISO8601 UTC (+00:00)
        ({"seat": "seat_d", "remaining": 0, "rearm": "2026-10-10T13:00:00"}, ["orig"]),
        # deadline FORBIDDEN (structural anti-loop)
        (
            {
                "seat": "seat_d",
                "remaining": 0,
                "rearm": "2026-10-10T13:00:00+00:00",
                "deadline": "2026-10-25T00:00:00+00:00",
            },
            ["orig"],
        ),
        # to FORBIDDEN (a refusal is an event, not a page)
        (
            {
                "seat": "seat_d",
                "remaining": 0,
                "rearm": "2026-10-10T13:00:00+00:00",
                "to": "seat_a",
            },
            ["orig"],
        ),
        # originating post must be cited in event refs
        ({"seat": "seat_d", "remaining": 0, "rearm": "2026-10-10T13:00:00+00:00"}, []),
    ],
)
def test_escalation_refusal_payload_rejected(payload: dict, refs: list) -> None:
    with pytest.raises(SubstrateError):
        Event(actor="station/seat_d", kind="escalation-refusal", payload=payload, refs=refs)


# -- option A: revision re-anchor payload --------------------


def test_bridge_mirror_revision_payload_accepted() -> None:
    ev = _event(
        kind="bridge-mirror",
        actor="dualrun",
        payload={
            "to": "seat_c",
            "path": "to-seat_c/2026-10-10_0800_seat_a-task-1.md",
            "sha256": "a" * 64,
            "revision": 2,
            "supersedes": "prior-event-id",
        },
        refs=["prior-event-id"],
    )
    assert ev.payload["revision"] == 2


@pytest.mark.parametrize(
    "payload",
    [
        # revision must be an int >= 2 (a first anchor carries no revision)
        {"to": "p", "path": "p", "sha256": "a" * 64, "revision": 1, "supersedes": "x"},
        {"to": "p", "path": "p", "sha256": "a" * 64, "revision": "2", "supersedes": "x"},
        {"to": "p", "path": "p", "sha256": "a" * 64, "revision": True, "supersedes": "x"},
        # a revision must cite the anchor it supersedes
        {"to": "p", "path": "p", "sha256": "a" * 64, "revision": 2},
        {"to": "p", "path": "p", "sha256": "a" * 64, "revision": 2, "supersedes": "  "},
    ],
)
def test_bridge_mirror_revision_payload_rejected(payload: dict) -> None:
    with pytest.raises(SubstrateError):
        Event(actor="dualrun", kind="bridge-mirror", payload=payload)
