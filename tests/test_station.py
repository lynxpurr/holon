"""WAKEGRID-001 acceptance tests — station watcher, poll fallback, escalation hook.

All I/O via tmp_path (substrate test precedent). Timing tests use generous
margins; the sentinel watcher's poll tick is shrunk via its constructor arg.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from holon.console.cli import app
from holon.station.runner import Station, StationError, parse_interval
from holon.station.watcher import SentinelWatcher
from holon.substrate.events import Event
from holon.substrate.fabric import Fabric

cli = CliRunner()

_T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


def _ts(minutes: float = 0.0) -> str:
    return (_T0 + timedelta(minutes=minutes)).isoformat()


def _post(to: str = "seat_d", *, ts: str | None = None, deadline: str | None = None,
          actor: str = "seat_c", refs: list[str] | None = None) -> Event:
    """A `to:`-addressed post (the payload carries the queue address)."""
    payload: dict[str, object] = {"title": "do a thing", "to": to}
    if deadline is not None:
        payload["deadline"] = deadline
    return Event(actor=actor, kind="task", payload=payload, refs=refs or [], ts=ts or _ts())


def _fabric(tmp_path: Path) -> tuple[Fabric, Path]:
    repo = tmp_path / "fab"
    fab = Fabric(repo)
    fab.init()
    return fab, repo


def _station(repo: Path, *, seat: str = "seat_d", lines: list[str] | None = None,
             now=None, escalate_mode: str | None = None) -> tuple[Station, list[str]]:
    lines = lines if lines is not None else []
    kwargs: dict[str, object] = {"emit": lines.append}
    if now is not None:
        kwargs["now"] = now
    if escalate_mode is not None:
        kwargs["escalate_mode"] = escalate_mode
    return Station(Fabric(repo), seat, repo, **kwargs), lines


# -- §5.1 poll + wake lines, causal order ------------------------------------


def test_wake_lines_causal_order_non_addressed_silent(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    e1 = _post(ts=_ts(0))                                   # to seat_d
    e2 = _post(ts=_ts(5), refs=[e1.id])                     # to seat_d, after e1
    e_other = _post(to="seat_a", ts=_ts(3))                 # addressed elsewhere
    e_state = Event(actor="seat_c", kind="state", ts=_ts(1),
                    payload={"from": "claimed", "to": "ratified"})  # no queue address
    for ev in (e_state, e1, e_other, e2):                   # append order ≠ causal order
        fab.append(ev)

    st, lines = _station(repo)
    out = st.sweep()

    assert lines == [f"WAKE {e1.id} task seat_c", f"WAKE {e2.id} task seat_c"]
    assert out == lines  # sweep() return mirrors emitted lines
    assert str(e_other.id) not in " ".join(lines)
    assert "state" not in " ".join(lines)


# -- §5.2 cursor idempotency ---------------------------------------------------


def test_cursor_idempotency_restart_replays_nothing(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    e1 = _post(ts=_ts(0))
    fab.append(e1)

    st, lines = _station(repo)
    assert st.sweep() == [f"WAKE {e1.id} task seat_c"]
    assert st.sweep() == []  # same epoch: nothing twice

    st2, _ = _station(repo)  # "restart": fresh process, same cursor file
    assert st2.sweep() == []  # already acked → replay zero lines

    e2 = _post(ts=_ts(3), refs=[e1.id])
    fab.append(e2)
    assert st2.sweep() == [f"WAKE {e2.id} task seat_c"]  # exactly once
    assert st2.sweep() == []

    import json

    state = json.loads((repo / "registry" / "station" / "seat_d" / "cursor.json").read_text())
    assert state["cursor"] == e2.id


# -- §5.3 --once is cron-composable ---------------------------------------------


def test_once_mode_cli_exits_0_after_one_sweep(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    e1 = _post(ts=_ts(0))
    e2 = _post(ts=_ts(1), refs=[e1.id])
    fab.append(e1)
    fab.append(e2)

    args = ["station", "run", "--seat", "seat_d", "--fabric", str(repo), "--once"]
    first = cli.invoke(app, args)
    assert first.exit_code == 0
    assert first.stdout.count("WAKE ") == 2

    second = cli.invoke(app, args)  # re-run (cron): idempotent, still exit 0
    assert second.exit_code == 0
    assert "WAKE" not in second.stdout


# -- §5.4 sentinel hint + cache-loss safety --------------------------------------


def test_sentinel_hint_beats_interval_cache_loss_still_delivers(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    watch = tmp_path / "wake"
    watch.mkdir()

    lines: list[str] = []
    st = Station(Fabric(repo), "seat_d", repo, emit=lines.append)
    stop = threading.Event()
    thread = threading.Thread(
        target=lambda: st.run(30.0, watch_dir=watch, stop=stop, watch_poll_seconds=0.05),
        daemon=True,
    )
    thread.start()
    try:
        time.sleep(0.2)  # let the watcher prime its baseline scan
        e1 = _post(ts=_ts(0))
        fab.append(e1)
        (watch / f"{e1.id}.wake").write_text("")  # producer drops a sentinel

        deadline = time.monotonic() + 2.0  # <2s despite a 30s interval
        while time.monotonic() < deadline and not lines:
            time.sleep(0.02)
        assert lines == [f"WAKE {e1.id} task seat_c"]  # hint → poll NOW
    finally:
        stop.set()
        thread.join(5.0)
        assert not thread.is_alive()

    # cache loss: delete every sentinel, post a new event, drop no sentinel —
    # a plain poll sweep (no --watch at all) still delivers it.
    for p in watch.glob("*.wake"):
        p.unlink()
    e2 = _post(ts=_ts(1), refs=[e1.id])
    fab.append(e2)
    st2, lines2 = _station(repo)
    assert st2.sweep() == [f"WAKE {e2.id} task seat_c"]


# -- §5.5 escalation hook ---------------------------------------------------------


def test_escalate_past_deadline_unclaimed_once(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    past = (_T0 - timedelta(hours=1)).isoformat()
    future = (_T0 + timedelta(hours=1)).isoformat()
    p_past = _post(deadline=past, ts=_ts(0))
    p_future = _post(deadline=future, ts=_ts(1))
    p_claimed = _post(deadline=past, ts=_ts(2))
    claim = Event(actor="seat_d", kind="claim", payload={"note": "mine"},
                  refs=[p_claimed.id], ts=_ts(3))
    for ev in (p_past, p_future, p_claimed, claim):
        fab.append(ev)

    st, lines = _station(repo, now=lambda: _ts(10))
    out = st.sweep()

    assert f"WAKE {p_past.id} task seat_c" in out
    assert f"ESCALATE {p_past.id} {past}" in out
    assert not any(ln.startswith(f"ESCALATE {p_future.id}") for ln in out)  # not yet due
    assert not any(ln.startswith(f"ESCALATE {p_claimed.id}") for ln in out)  # claimed
    assert not any(ln.startswith(f"WAKE {claim.id}") for ln in out)  # claim has no `to:`

    assert st.sweep() == []  # ESCALATE fires once per cursor epoch…
    st2, _ = _station(repo, now=lambda: _ts(11))
    assert st2.sweep() == []  # …and stays once across restarts (persisted)

    st3, lines3 = _station(repo, now=lambda: _ts(120))  # future deadline passes later
    assert st3.sweep() == [f"ESCALATE {p_future.id} {future}"]
    assert lines3 == [f"ESCALATE {p_future.id} {future}"]


# -- units: interval parsing, watcher semantics, corrupt cursor -------------------


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("30s", 30.0), ("500ms", 0.5), ("2m", 120.0), ("1h", 3600.0), ("5", 5.0), ("1.5", 1.5)],
)
def test_parse_interval(text: str, seconds: float) -> None:
    assert parse_interval(text) == seconds


@pytest.mark.parametrize("text", ["0s", "-5", "x", "", "1y"])
def test_parse_interval_rejects(text: str) -> None:
    with pytest.raises(StationError):
        parse_interval(text)


def test_sentinel_watcher_hint_semantics(tmp_path) -> None:
    watch = tmp_path / "wake"
    watch.mkdir()
    trigger = threading.Event()
    watcher = SentinelWatcher(watch, trigger, poll_seconds=0.02)
    watcher.start()
    try:
        time.sleep(0.1)
        assert not trigger.is_set()  # quiet dir: no storm

        sentinel = watch / "evt1.wake"
        sentinel.write_text("")
        assert trigger.wait(2.0)
        trigger.clear()

        time.sleep(0.15)
        assert not trigger.is_set()  # sitting sentinel does not re-trigger

        sentinel.unlink()  # deletion is inert (cache loss changes nothing)
        time.sleep(0.15)
        assert not trigger.is_set()

        sentinel.write_text("")  # re-drop fires again (new mtime)
        assert trigger.wait(2.0)
    finally:
        watcher.stop()


def test_corrupt_cursor_is_loud(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    cursor = repo / "registry" / "station" / "seat_d" / "cursor.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("{not json")
    st, _ = _station(repo)
    with pytest.raises(StationError):
        st.sweep()

# -- corrupt escalation config errors are locatable -----------

def _esc_json(repo: Path, text: str) -> Path:
    """Raw escalation.json fixture for corrupt-config cases (bypasses the
    valid-config helper _esc_config below on purpose)."""
    path = repo / "registry" / "station" / "seat_d" / "escalation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _esc_err(tmp_path, text: str) -> str:
    """Run one sweep against a raw escalation.json; return the raised message."""
    _fabric(tmp_path)
    repo = tmp_path / "fab"
    _esc_json(repo, text)
    st, _ = _station(repo)
    with pytest.raises(StationError) as exc_info:
        st.sweep()
    return str(exc_info.value)


@pytest.mark.parametrize(
    ("text", "needles"),
    [
        # blank (whitespace-only) entry: index + reason + visible value
        ('{"chain": ["seat_a", "  ", "seat_c"]}', ("chain[1]", "blank seat id", "'  '")),
        # empty-string entry
        ('{"chain": ["", "seat_c"]}', ("chain[0]", "blank seat id", "''")),
        # non-str entry: index + type + visible value
        ('{"chain": ["seat_a", 42]}', ("chain[1]", "not a string", "42")),
    ],
)
def test_corrupt_esc_config_chain_is_locatable(tmp_path, text, needles) -> None:
    msg = _esc_err(tmp_path, text)
    for needle in needles:
        assert needle in msg
    assert "escalation.json" in msg  # the file path rides along


def test_corrupt_esc_config_top_level_type_is_named(tmp_path) -> None:
    msg = _esc_err(tmp_path, '["seat_a"]')
    assert "expected a JSON object" in msg
    assert "got list" in msg


def test_corrupt_esc_config_after_s_names_offender(tmp_path) -> None:
    msg = _esc_err(tmp_path, '{"chain": ["seat_a"], "after_s": "5"}')
    assert "after_s must be int >= 0" in msg
    assert "got str" in msg and "'5'" in msg


def test_corrupt_esc_config_repr_is_bounded(tmp_path) -> None:
    # a huge offending value must not flood the error (bounded repr)
    msg = _esc_err(tmp_path, '{"chain": ["' + (" " * 300) + '"]}')
    assert "chain[0]" in msg and "blank seat id" in msg
    assert "... (" in msg          # truncation marker
    assert len(msg) < 400


# -- WAKEGRID-002 v2: governed escalation auto-post (K G1 C0/C1/C2/Q1-Q4) ------


def _esc_config(repo: Path, seat: str = "seat_d", chain: tuple[str, ...] = ("seat_a",),
                after_s: int = 0) -> Path:
    """registry/station/<seat>/escalation.json — WAKEGRID-002 opt-in config
    (runtime state, sits next to cursor.json)."""
    import json

    path = repo / "registry" / "station" / seat / "escalation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"chain": list(chain), "after_s": after_s}))
    return path


def _escalations(repo: Path) -> list[Event]:
    epoch = "0001-01-01T00:00:00+00:00"
    return [ev for ev in Fabric(repo).read_since(epoch) if ev.kind == "escalation"]


# §4.1 — exactly one governed post, idempotent across restarts
def test_wg2_autopost_once_and_idempotent_across_restart(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10))  # 70 min overdue
    out = st.sweep()

    (esc_ev,) = _escalations(repo)
    assert esc_ev.actor == "station/seat_d"                      # §2.5 actor 标注
    assert esc_ev.payload["to"] == "seat_a"
    assert esc_ev.refs == [post.id] and esc_ev.payload["refs"] == [post.id]
    assert esc_ev.payload["elapsed"] == 4200                    # 70 min in seconds
    assert isinstance(esc_ev.payload["pid"], int)               # Q4
    assert "deadline" not in esc_ev.payload                     # C0 承重墙
    assert f"ESCALATION {esc_ev.id} seat_a {post.id}" in out

    assert st.sweep() == []                                      # in-epoch idempotent
    st2, _ = _station(repo, now=lambda: _ts(11))                 # …and across restart
    assert st2.sweep() == []
    assert len(_escalations(repo)) == 1


# §4.2 — loop guard: an escalation event itself never escalates (C0-2)
def test_wg2_escalation_event_never_escalates(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    orig = _post(deadline=(_T0 - timedelta(hours=2)).isoformat(), ts=_ts(0))
    loop = Event(actor="station/seat_a", kind="escalation",
                 payload={"to": "seat_d", "refs": [orig.id], "elapsed": 7200,
                          "actor": "station/seat_a", "pid": 1},
                 refs=[orig.id], ts=_ts(1))  # no deadline field — real shape
    for ev in (orig, loop):
        fab.append(ev)

    st, _ = _station(repo, now=lambda: _ts(10))
    st.sweep()

    # station/seat_d posted exactly one escalation — for the original post only.
    # (The fixture `loop` event is itself kind=escalation with actor
    # station/seat_a; it must never be re-escalated.)
    posted = [e for e in _escalations(repo) if e.actor == "station/seat_d"]
    assert [e.refs for e in posted] == [[orig.id]]
    assert not any(e.refs == [loop.id] for e in _escalations(repo))


# §4.3a — dry prints a plan, touches neither fabric nor cursor
def test_wg2_dry_prints_plan_touches_nothing_then_auto_still_fires(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10), escalate_mode="dry")
    out = st.sweep()
    assert _escalations(repo) == []
    assert any(ln.startswith(f"ESCALATE-PLAN {post.id} -> seat_a") for ln in out)
    import json
    cursor = json.loads(
        (repo / "registry" / "station" / "seat_d" / "cursor.json").read_text()
    )
    assert cursor["escalated"] == []  # dry consumes nothing → auto still fires

    st_auto, _ = _station(repo, now=lambda: _ts(11))
    st_auto.sweep()
    assert len(_escalations(repo)) == 1


# §4.3b — no-autopost = pure WAKEGRID-001 hook, verbatim
def test_wg2_no_autopost_is_pure_hook_wakegrid001(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10), escalate_mode="off")
    assert st.sweep() == [f"WAKE {post.id} task seat_c", f"ESCALATE {post.id} {past}"]
    assert _escalations(repo) == []
    assert st.sweep() == []  # once-per-post hook semantics preserved


# §4.4 — no config: zero auto-post, default unchanged
def test_wg2_no_config_zero_autopost_default_unchanged(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10))  # auto mode, but no config file
    out = st.sweep()
    assert f"ESCALATE {post.id} {past}" in out   # hook still prints (001)
    assert _escalations(repo) == []              # but nothing is posted


# §4.5 — CLI integration: --once posts a governed escalation
def test_wg2_cli_once_integration(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    result = cli.invoke(
        app, ["station", "run", "--seat", "seat_d", "--fabric", str(repo), "--once"]
    )
    assert result.exit_code == 0
    (esc_ev,) = _escalations(repo)
    assert esc_ev.refs == [post.id] and esc_ev.payload["to"] == "seat_a"
    assert "ESCALATION" in result.stdout


# §4.7 — C1: fire only once now >= deadline + after_s
def test_wg2_after_s_grace_not_satisfied_then_satisfied(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo, after_s=7200)  # 2h grace past the deadline
    deadline = (_T0 - timedelta(hours=1)).isoformat()  # only 1h overdue at t=10min
    post = _post(deadline=deadline, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10))
    out = st.sweep()
    assert _escalations(repo) == []
    assert not any(ln.startswith("ESCALATE ") for ln in out)  # silent until due

    st2, _ = _station(repo, now=lambda: _ts(130))  # 190 min overdue > 2h grace
    st2.sweep()
    assert len(_escalations(repo)) == 1


# §4.8 — C2: cap 3 per sweep, earliest deadline first
def test_wg2_cap_three_earliest_deadline_first(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    posts = []
    for i, minutes in enumerate((50, 40, 30, 20, 10)):  # posting order ≠ due order
        deadline = (_T0 - timedelta(minutes=minutes)).isoformat()
        p = _post(deadline=deadline, ts=_ts(i))
        fab.append(p)
        posts.append((deadline, p))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()
    esc = _escalations(repo)
    assert len(esc) == 3  # cap (Q4)
    earliest = sorted(posts, key=lambda t: t[0])[:3]  # most overdue first (C2)
    # Order is asserted on the emitted lines: every escalation carries the sweep
    # clock, so fabric read order (ts, id) is not the posting order.
    posted = [ln.split()[3] for ln in out if ln.startswith("ESCALATION ")]
    assert posted == [p.id for _, p in earliest]

    st2, _ = _station(repo, now=lambda: _ts(1))  # next sweep drains the rest
    st2.sweep()
    assert len(_escalations(repo)) == 5


# C0-2 — policy-layer whitelist: non-post kinds never auto-escalate
def test_wg2_kind_whitelist_filters_non_post_kinds(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    rogue = Event(actor="seat_c", kind="state",
                  payload={"from": "x", "to": "seat_d", "deadline": past}, ts=_ts(0))
    fab.append(rogue)

    st, _ = _station(repo, now=lambda: _ts(10))
    out = st.sweep()
    assert _escalations(repo) == []
    assert not any(ln.startswith("ESCALATE ") for ln in out)


# Q3 — chain takes the first element only
def test_wg2_chain_takes_first_element_only(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo, chain=("seat_a", "seat_c"))
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)

    st, _ = _station(repo, now=lambda: _ts(10))
    st.sweep()
    (esc_ev,) = _escalations(repo)
    assert esc_ev.payload["to"] == "seat_a"


# -- `holon station status` — read-only runtime summary ---------


def _tree_digest(root: Path) -> list[tuple[str, str]]:
    """(relpath, sha256) per regular file under root, `.git` excluded —
    the read-only assertion substrate (byte-identical before/after)."""
    out: list[tuple[str, str]] = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".git" not in p.relative_to(root).parts:
            out.append(
                (str(p.relative_to(root)), hashlib.sha256(p.read_bytes()).hexdigest())
            )
    return out


def test_status_cli_happy_path_real_state(tmp_path) -> None:
    """Real state (from a real `station run --once`): cursor, escalated count,
    chain head + after_s — and byte-identical files before/after."""
    fab, repo = _fabric(tmp_path)
    _esc_config(repo, chain=("seat_a",), after_s=60)
    post = _post(deadline=(_T0 - timedelta(hours=1)).isoformat(), ts=_ts(0))
    fab.append(post)

    run = cli.invoke(
        app, ["station", "run", "--seat", "seat_d", "--fabric", str(repo), "--once"]
    )
    assert run.exit_code == 0  # cursor acked + one governed escalation posted

    before = _tree_digest(repo)
    result = cli.invoke(app, ["station", "status", "--seat", "seat_d", "--fabric", str(repo)])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "seat: seat_d",
        f"cursor: {post.id}",
        "escalated: 1",
        "escalation: seat_a (after_s: 60)",
    ]
    assert _tree_digest(repo) == before  # strict zero writes


def test_status_cli_fresh_seat_placeholders(tmp_path) -> None:
    """Never-run seat: new-station semantics (cursor none / escalated 0 /
    pure WAKEGRID-001 hook), no crash, and no state file created."""
    _, repo = _fabric(tmp_path)
    before = _tree_digest(repo)

    result = cli.invoke(app, ["station", "status", "--seat", "seat_d", "--fabric", str(repo)])

    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "seat: seat_d",
        "cursor: none",
        "escalated: 0",
        "escalation: pure WAKEGRID-001 hook (no chain configured)",
    ]
    assert _tree_digest(repo) == before  # not even the state dir was created


def test_status_cli_corrupt_cursor_fails_loud_exit_2(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    cursor = repo / "registry" / "station" / "seat_d" / "cursor.json"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("{not json")
    before = _tree_digest(repo)

    result = cli.invoke(app, ["station", "status", "--seat", "seat_d", "--fabric", str(repo)])

    assert result.exit_code == 2  # fail loud, never silently swallowed
    assert "corrupt" in result.output
    assert _tree_digest(repo) == before


def test_status_cli_corrupt_escalation_config_fails_loud_exit_2(tmp_path) -> None:
    """Corrupt escalation.json (chain not a list) fails loud too — the same
    corrupt-cursor precedent _load_escalation_config already carries."""
    _, repo = _fabric(tmp_path)
    bad = repo / "registry" / "station" / "seat_d" / "escalation.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text('{"after_s": 5}')  # parses as JSON, fails the schema

    result = cli.invoke(app, ["station", "status", "--seat", "seat_d", "--fabric", str(repo)])

    assert result.exit_code == 2
    assert "corrupt" in result.output


def test_status_help_does_not_load_station_code() -> None:
    """Lazy import holds: `holon --help` (fresh interpreter) loads no
    holon.station.* module — CLI startup stays free of station code."""
    code = (
        "import sys; "
        "from typer.testing import CliRunner; "
        "from holon.console.cli import app; "
        "r = CliRunner().invoke(app, ['--help']); "
        "assert r.exit_code == 0, r.output; "
        "leaked = sorted(m for m in sys.modules if m.startswith('holon.station')); "
        "print('LEAKED: ' + ', '.join(leaked) if leaked else 'CLEAN')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parent.parent,
    )
    assert "CLEAN" in proc.stdout


# -- T2: corrupt escalation config — errors are locatable ----------------------


def _esc_raw(repo: Path, payload: object, seat: str = "seat_d") -> Path:
    """escalation.json with an arbitrary (still valid-JSON) shape — the
    corruption cases `_esc_config` cannot express."""
    import json

    path = repo / "registry" / "station" / seat / "escalation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _esc_error(repo: Path) -> str:
    """Sweep once, expect the corrupt-config StationError, return its message."""
    st, _ = _station(repo)
    with pytest.raises(StationError) as excinfo:
        st.sweep()
    return str(excinfo.value)


def test_esc_blank_chain_element_reports_index_and_value(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a", "   "], "after_s": 0})

    msg = _esc_error(repo)
    assert "chain[1]" in msg                    # WHICH entry — not just "chain"
    assert "blank seat id" in msg
    assert "'   '" in msg                       # the actual (repr'd) value


def test_esc_empty_chain_element_reports_index(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": [""], "after_s": 0})

    msg = _esc_error(repo)
    assert "chain[0]" in msg and "blank seat id" in msg


def test_esc_non_str_chain_element_reports_index_value_type(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a", 42], "after_s": 0})

    msg = _esc_error(repo)
    assert "chain[1]" in msg
    assert "not a string" in msg and "int" in msg
    assert "42" in msg


def test_esc_chain_not_a_list_reports_type_and_value(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": "seat_a"})

    msg = _esc_error(repo)
    assert "chain must be a list of seat ids" in msg
    assert "got str" in msg and "'seat_a'" in msg


def test_esc_config_not_object_reports_type(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, ["seat_a"])

    msg = _esc_error(repo)
    assert "expected a JSON object" in msg and "got list" in msg


def test_esc_bad_after_s_reports_value_and_type(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a"], "after_s": "5"})

    msg = _esc_error(repo)
    assert "after_s must be int >= 0" in msg
    assert "got str" in msg and "'5'" in msg


def test_esc_offending_value_repr_is_bounded(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a", list(range(500))], "after_s": 0})

    msg = _esc_error(repo)
    assert "chain[1]" in msg and "chars)" in msg  # truncated, not a 2 KB dump
    assert len(msg) < 400


def test_esc_valid_chain_unaffected_and_silent(tmp_path, capsys) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)                           # chain ("seat_a",) — well formed
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))

    st, _ = _station(repo, now=lambda: _ts(10))
    st.sweep()

    (esc_ev,) = _escalations(repo)
    assert esc_ev.payload["to"] == "seat_a"     # governed path unchanged
    assert capsys.readouterr().err == ""        # single-entry chain: no warning


def test_esc_multi_element_chain_warning_regression(tmp_path, capsys) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo, chain=("seat_a", "seat_c", "principal"))
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))

    st, _ = _station(repo, now=lambda: _ts(10))
    st.sweep()

    err = capsys.readouterr().err
    assert "3 entries" in err and "'seat_a'" in err and "v0.3" in err
    (esc_ev,) = _escalations(repo)
    assert esc_ev.payload["to"] == "seat_a"


# -- review 2026-12-13: C2 ordering parses; posted escalations are idempotent --


def test_wg2_cap_orders_by_parsed_deadline_across_offsets(tmp_path) -> None:
    """C2 orders by the parsed instant, not by lexicographic text order.

    ``12:00+08:00`` is the earliest deadline here (04:00Z) yet sorts last as a
    string, so a text sort would escalate the wrong three under the 3/sweep cap.
    """
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    deadlines = [
        "2026-10-10T11:00:00+00:00",  # 1h overdue at _T0 (12:00Z)
        "2026-10-10T11:30:00",         # naive → UTC, 30min overdue
        "2026-10-10T12:00:00+08:00",   # 04:00Z → 8h overdue (most overdue)
        "2026-10-10T11:45:00+00:00",   # 15min overdue
    ]
    posts = []
    for i, deadline in enumerate(deadlines):
        p = _post(deadline=deadline, ts=_ts(i))
        fab.append(p)
        posts.append(p)

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()

    esc = _escalations(repo)
    assert len(esc) == 3
    # most overdue first: +08:00 (8h), 11:00Z (1h), naive 11:30 (30min) —
    # asserted on the emitted lines (fabric read order ties on the sweep clock)
    posted = [ln.split()[3] for ln in out if ln.startswith("ESCALATION ")]
    assert posted == [posts[2].id, posts[0].id, posts[1].id]


def test_wg2_no_repost_when_cursor_lost_after_append(tmp_path) -> None:
    """An escalation already in the fabric is that post's escalation.

    Simulates a sweep that appended and then died before saving the cursor:
    the next sweep must not post a duplicate for the same original.
    """
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)
    fab.append(Event(
        actor="station/seat_d", kind="escalation",
        payload={"to": "seat_a", "refs": [post.id], "elapsed": 3600,
                 "actor": "station/seat_d", "pid": 1},
        refs=[post.id], ts=_ts(1),
    ))

    st, _ = _station(repo, now=lambda: _ts(10))
    out = st.sweep()

    assert len(_escalations(repo)) == 1  # no duplicate
    assert not any(ln.startswith("ESCALATE") for ln in out)


# -- wiring: opt-in per-seat escalation budget (2026-12-13) ---------


def _budget_config(repo: Path, budget: int, window_s: int = 3600) -> None:
    _esc_raw(repo, {"chain": ["seat_a"], "after_s": 0,
                    "budget": budget, "window_s": window_s})


def test_budget_refuses_after_limit_and_names_seat(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=2)
    past = (_T0 - timedelta(hours=1)).isoformat()
    for i in range(3):
        fab.append(_post(deadline=past, ts=_ts(i)))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()

    assert len(_escalations(repo)) == 2          # the cap is 3; the budget is 2
    refused = [ln for ln in out if ln.startswith("ESCALATE-REFUSED ")]
    assert len(refused) == 1
    assert "seat=seat_d" in refused[0]
    assert "remaining=0" in refused[0] and "rearm=" in refused[0]

    import json
    cursor = json.loads(
        (repo / "registry" / "station" / "seat_d" / "cursor.json").read_text()
    )
    assert cursor["budget_refused"] == 1


def test_budget_zero_refuses_first_post(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=0)
    fab.append(_post(deadline=(_T0 - timedelta(hours=1)).isoformat(), ts=_ts(0)))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()

    assert _escalations(repo) == []
    assert any(ln.startswith("ESCALATE-REFUSED ") for ln in out)


def test_budget_rearms_after_window_rollover(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1, window_s=3600)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))
    fab.append(_post(deadline=past, ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))    # window [12:00, 13:00)
    st.sweep()
    assert len(_escalations(repo)) == 1           # one posted, one refused

    st2, _ = _station(repo, now=lambda: _ts(60))  # next window: re-armed
    st2.sweep()
    assert len(_escalations(repo)) == 2


def test_budget_counts_only_this_station(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1)
    past = (_T0 - timedelta(hours=1)).isoformat()
    post = _post(deadline=past, ts=_ts(0))
    fab.append(post)
    # another seat's escalation must not consume this seat's budget
    fab.append(Event(actor="station/seat_a", kind="escalation",
                     payload={"to": "seat_d", "refs": [post.id], "elapsed": 10,
                              "actor": "station/seat_a", "pid": 1},
                     refs=[post.id], ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))
    st.sweep()

    ours = [e for e in _escalations(repo) if e.actor == "station/seat_d"]
    assert len(ours) == 1                        # still allowed: used == 0


def test_budget_state_survives_restart_from_event_log(tmp_path) -> None:
    """Budget is derived from the fabric, not from process state."""
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))
    fab.append(_post(deadline=past, ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))
    st.sweep()
    assert len(_escalations(repo)) == 1

    fresh, _ = _station(repo, now=lambda: _ts(1))  # "restart": new object
    out = fresh.sweep()
    assert len(_escalations(repo)) == 1            # still refused
    assert any(ln.startswith("ESCALATE-REFUSED ") for ln in out)


def test_budget_absent_keeps_unlimited_behaviour(tmp_path) -> None:
    """No budget field ⇒ pre-T2 behaviour (zero change by default)."""
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)  # chain only, no budget
    past = (_T0 - timedelta(hours=1)).isoformat()
    for i in range(3):
        fab.append(_post(deadline=past, ts=_ts(i)))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()

    assert len(_escalations(repo)) == 3
    assert not any(ln.startswith("ESCALATE-REFUSED ") for ln in out)


def test_corrupt_budget_config_fails_loud(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a"], "after_s": 0, "budget": "2"})
    msg = _esc_error(repo)
    assert "budget must be int >= 0" in msg and "got str" in msg


def test_corrupt_window_s_config_fails_loud(tmp_path) -> None:
    _, repo = _fabric(tmp_path)
    _esc_raw(repo, {"chain": ["seat_a"], "after_s": 0, "budget": 2, "window_s": 0})
    msg = _esc_error(repo)
    assert "window_s must be int > 0" in msg


# -- a refusal is an auditable event (2026-12-13) -----------


def _refusals(repo: Path) -> list[Event]:
    epoch = "0001-01-01T00:00:00+00:00"
    return [ev for ev in Fabric(repo).read_since(epoch)
            if ev.kind == "escalation-refusal"]


def test_refusal_appends_one_auditable_event(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))
    fab.append(_post(deadline=past, ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()

    refused = [ln for ln in out if ln.startswith("ESCALATE-REFUSED ")]
    assert len(refused) == 1
    refused_id = refused[0].split()[1]

    events = _refusals(repo)
    assert len(events) == 1
    ev = events[0]
    assert ev.actor == "station/seat_d"
    assert ev.refs == [refused_id]           # cites the refused original
    assert ev.payload["seat"] == "seat_d"
    assert ev.payload["remaining"] == 0
    assert ev.payload["rearm"].endswith("+00:00")
    assert "to" not in ev.payload and "deadline" not in ev.payload
    assert any(ln.startswith("REFUSAL ") for ln in out)


def test_refusal_event_not_duplicated_across_sweeps_and_restart(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))
    fab.append(_post(deadline=past, ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))
    st.sweep()
    assert len(_refusals(repo)) == 1

    st.sweep()                                     # same window, still refused
    assert len(_refusals(repo)) == 1

    fresh, _ = _station(repo, now=lambda: _ts(1))  # "restart": new object
    out = fresh.sweep()
    assert len(_refusals(repo)) == 1               # derived from the log
    assert any(ln.startswith("ESCALATE-REFUSED ") for ln in out)


def test_refusal_event_appends_again_in_a_new_window(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=0, window_s=3600)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))

    st, _ = _station(repo, now=lambda: _ts(0))
    st.sweep()
    assert len(_refusals(repo)) == 1

    st2, _ = _station(repo, now=lambda: _ts(60))  # next window, budget still 0
    st2.sweep()
    events = _refusals(repo)
    assert len(events) == 2                       # a new window is a new refusal
    assert events[0].payload["rearm"] != events[1].payload["rearm"]


def test_refused_post_stays_candidate_after_refusal_event(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _budget_config(repo, budget=1, window_s=3600)
    past = (_T0 - timedelta(hours=1)).isoformat()
    fab.append(_post(deadline=past, ts=_ts(0)))
    fab.append(_post(deadline=past, ts=_ts(1)))

    st, _ = _station(repo, now=lambda: _ts(0))
    out = st.sweep()
    refused_id = next(ln.split()[1] for ln in out if ln.startswith("ESCALATE-REFUSED "))
    assert len(_refusals(repo)) == 1

    st2, _ = _station(repo, now=lambda: _ts(60))  # re-armed
    st2.sweep()
    esc = _escalations(repo)
    assert len(esc) == 2
    assert any(refused_id in e.refs for e in esc)  # the refusal event blocked nothing


def test_no_refusal_events_without_budget(tmp_path) -> None:
    fab, repo = _fabric(tmp_path)
    _esc_config(repo)  # chain only, no budget
    past = (_T0 - timedelta(hours=1)).isoformat()
    for i in range(3):
        fab.append(_post(deadline=past, ts=_ts(i)))

    st, _ = _station(repo, now=lambda: _ts(0))
    st.sweep()

    assert _refusals(repo) == []      # zero default change
    assert len(_escalations(repo)) == 3
