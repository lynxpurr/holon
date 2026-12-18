"""Station runner — poll loop, cursor ack, escalation hook + governed auto-post.

Timeliness model (two-layer, WAKEGRID-001 §1): the fabric poll is the layer of
**correctness**; wake side-channels are a layer of **cache**. This module owns
the poll side and the output contract:

- ``WAKE <event-id> <kind> <from>`` — one line per new ``to: <seat>`` event,
  causal order, flushed immediately (``from`` = event actor).
- ``ESCALATE <event-id> <deadline>`` — once per past-deadline **unclaimed**
  ``to: <seat>`` post (pure WAKEGRID-001 hook; the default when no escalation
  config exists — zero behavior change without opt-in).
- ``ESCALATION <event-id> <target-seat> <orig-id>`` — fabric event appended
  when a governed station auto-posts (WAKEGRID-002: escalation.json present
  and mode ``auto``).
- ``ESCALATE-PLAN <orig-id> -> <target> (<N>s overdue) [dry]`` — dry mode:
  planned posts printed; fabric and cursor untouched.
- ``ESCALATE-REFUSED <orig-id> seat=<seat> remaining=0 rearm=<iso>`` —
  the governed post was refused because the seat spent its escalation budget for
  the current window. Nothing is published and the post stays a candidate, so it
  is retried after the re-arm deadline. Only emitted when ``budget`` is configured.
- ``REFUSAL <event-id> <orig-id>`` — the auditable fabric event
  appended when a governed post is refused, at most once per original post per
  re-arm window (dedup derived from the event log, so a restart never duplicates
  it). It carries no ``to`` and no ``deadline`` — a refusal is an event, not a page.

Cursor (``registry/station/<seat>/cursor.json`` under the cursor root) is
runtime state, not repo content. Crash safety is
write-after-ack only: the cursor never runs ahead of flushed output, and a
re-run replays nothing already acked. Escalated ids persist in the same file
so ESCALATE fires exactly once per post across restarts.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from holon.substrate.events import Event, now_iso
from holon.substrate.fabric import Fabric

# Everything-before-this sentinel: read_since treats it as an ISO ts filter,
# so a fresh cursor (never written) replays the full history.
_EPOCH = "0001-01-01T00:00:00+00:00"

_INTERVAL_RE = re.compile(r"^([0-9]*\.?[0-9]+)\s*(ms|s|m|h)?$")
_INTERVAL_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

# WAKEGRID-002 v2 governance (K G1 2026-10-24: C0-2 / C2 / Q4).
_ESCALATABLE_KINDS = ("task", "receipt")  # policy-layer anti-loop whitelist
_MAX_AUTOPOSTS_PER_SWEEP = 3  # storm valve (implied 360/s at 30s interval)
_ESCALATE_MODES = ("auto", "dry", "off")


class StationError(ValueError):
    """Raised for bad station invocation or corrupt cursor state."""


def _kind(value: object) -> str:
    """JSON-ish type label for error messages (bool before int, None as null)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    return type(value).__name__


def _brief(value: object, limit: int = 80) -> str:
    """``repr()`` capped for error messages. A corrupt config can hold any value,
    so the offending entry stays visible (operators can grep their file for it)
    without dumping an unbounded blob into the raised error."""
    text = repr(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... ({len(text)} chars)"


def _window_bounds(now: str, window_s: int) -> tuple[float, float]:
    """Global fixed window containing ``now`` (aligned to the Unix epoch).

    Global alignment (not per-seat rolling) is the T2 spec's recommended answer
    to Q-T2-1: every seat's window boundary falls on the same instant, so a
    rotation round scores identically.
    """
    moment = datetime.fromisoformat(now)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    epoch = moment.timestamp()
    start = (epoch // window_s) * window_s
    return start, start + window_s


def _deadline_key(deadline: str) -> datetime:
    """Sort key for a deadline string: the parsed instant (naive = UTC).

    Lexicographic ordering of ISO strings is wrong across mixed UTC offsets —
    ``12:00+08:00`` sorts after ``11:00Z`` as text yet is eight hours earlier —
    so C2 ordering parses instead of comparing text.
    """
    try:
        due = datetime.fromisoformat(deadline)
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)  # unparseable sorts last
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return due


def _interruptible_wait(
    trigger: threading.Event, stop: threading.Event | None, timeout: float
) -> str:
    """Wait up to ``timeout`` for a sentinel hint; yield to ``stop`` checks.

    Returns "trigger" | "stop" | "timeout". Sliced waits (50ms) keep an
    external stop responsive even without a watcher attached.
    """
    deadline = time.monotonic() + timeout
    while True:
        if trigger.wait(timeout=0.05):
            trigger.clear()
            return "trigger"
        if stop is not None and stop.is_set():
            return "stop"
        if time.monotonic() >= deadline:
            return "timeout"


def parse_interval(text: str) -> float:
    """Parse ``30s`` / ``500ms`` / ``2m`` / ``1.5`` (bare = seconds) → seconds."""
    m = _INTERVAL_RE.match(text.strip().lower())
    if not m:
        raise StationError(f"bad interval {text!r}: expected e.g. 30s, 500ms, 2m, 1h, or 5")
    seconds = float(m.group(1)) * _INTERVAL_UNITS[m.group(2) or "s"]
    if seconds <= 0:
        raise StationError(f"interval must be positive, got {text!r}")
    return seconds


def _print_line(line: str) -> None:
    print(line, flush=True)


class Station:
    """One seat's watcher over a fabric. One process per seat (MVP)."""

    def __init__(
        self,
        fabric: Fabric,
        seat: str,
        cursor_root: str | Path,
        *,
        emit: Callable[[str], None] = _print_line,
        now: Callable[[], str] = now_iso,
        escalate_mode: str = "auto",
    ) -> None:
        if not seat or not isinstance(seat, str):
            raise StationError("seat must be a non-empty seat id")
        if escalate_mode not in _ESCALATE_MODES:
            raise StationError(
                f"escalate_mode must be one of {_ESCALATE_MODES}, got {escalate_mode!r}"
            )
        self.fabric = fabric
        self.seat = seat
        self.cursor_path = Path(cursor_root) / "registry" / "station" / seat / "cursor.json"
        self.escalate_mode = escalate_mode
        self.emit = emit
        self.now = now

    # -- cursor state -------------------------------------------------------

    def _load_state(self) -> dict:
        if not self.cursor_path.is_file():
            return {"seat": self.seat, "cursor": None, "escalated": [], "budget_refused": 0}
        try:
            data = json.loads(self.cursor_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise StationError(f"corrupt cursor file {self.cursor_path}: {exc}") from exc
        cursor, escalated = data.get("cursor"), data.get("escalated", [])
        if not isinstance(cursor, str) and cursor is not None:
            raise StationError(f"corrupt cursor file {self.cursor_path}: cursor not an id")
        if not isinstance(escalated, list) or not all(isinstance(e, str) for e in escalated):
            raise StationError(f"corrupt cursor file {self.cursor_path}: escalated not list[str]")
        refused = data.get("budget_refused", 0)
        if not isinstance(refused, int) or isinstance(refused, bool) or refused < 0:
            raise StationError(
                f"corrupt cursor file {self.cursor_path}: budget_refused not int >= 0"
            )
        return {
            "seat": self.seat,
            "cursor": cursor,
            "escalated": escalated,
            "budget_refused": refused,
        }

    def _save_state(self, state: dict) -> None:
        """Atomic write (tmp + os.replace)."""
        self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cursor_path.with_name(f".{self.seat}.cursor.json.tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.cursor_path)

    def _load_escalation_config(self) -> dict | None:
        """WAKEGRID-002 v2 — registry/station/<seat>/escalation.json (runtime
        state; sits next to cursor.json).

        Returns None when absent or the chain is empty (pure WAKEGRID-001 hook
        — zero behavior change), else ``{"chain": <target>, "after_s": int}``
        with Q3 semantics: only the FIRST chain element is active and a longer
        chain warns on stderr (second hop = v0.3). Q2: after_s defaults to 0
        (escalate the moment the deadline passes; C1: it is grace PAST the
        deadline, i.e. fire at now >= deadline + after_s).
        Chain entries must be non-blank seat ids. A corrupt config fails loud
        (corrupt-cursor precedent) with a locatable message: the offending chain
        index plus its (bounded) repr, so the operator can find the entry."""
        path = self.cursor_path.parent / "escalation.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise StationError(f"corrupt escalation config {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise StationError(
                f"corrupt escalation config {path}: expected a JSON object, "
                f"got {_kind(data)}: {_brief(data)}"
            )
        chain = data.get("chain")
        if not isinstance(chain, list):
            raise StationError(
                f"corrupt escalation config {path}: chain must be a list of seat ids, "
                f"got {_kind(chain)}: {_brief(chain)}"
            )
        for idx, entry in enumerate(chain):
            if isinstance(entry, str) and entry.strip():
                continue
            problem = (
                "blank seat id" if isinstance(entry, str)
                else f"not a string (got {_kind(entry)})"
            )
            raise StationError(
                f"corrupt escalation config {path}: chain[{idx}] {problem}: {_brief(entry)}"
            )
        after_s = data.get("after_s", 0)
        if not isinstance(after_s, int) or isinstance(after_s, bool) or after_s < 0:
            raise StationError(
                f"corrupt escalation config {path}: after_s must be int >= 0, "
                f"got {_kind(after_s)}: {_brief(after_s)}"
            )
        budget = data.get("budget")
        if budget is not None and (
            not isinstance(budget, int) or isinstance(budget, bool) or budget < 0
        ):
            raise StationError(
                f"corrupt escalation config {path}: budget must be int >= 0, "
                f"got {_kind(budget)}: {_brief(budget)}"
            )
        window_s = data.get("window_s")
        if window_s is not None and (
            not isinstance(window_s, int) or isinstance(window_s, bool) or window_s <= 0
        ):
            raise StationError(
                f"corrupt escalation config {path}: window_s must be int > 0, "
                f"got {_kind(window_s)}: {_brief(window_s)}"
            )
        if budget is not None and window_s is None:
            window_s = 3600  # documented default when only a budget is given
        if not chain:
            return None
        if len(chain) > 1:
            print(
                f"# warn: escalation chain has {len(chain)} entries; only the first "
                f"({chain[0]!r}) is active (second hop = v0.3, Q3)",
                file=sys.stderr,
            )
        return {
            "chain": chain[0],
            "after_s": after_s,
            # Opt-in: absent budget ⇒ unlimited, i.e. the pre-budget
            # behaviour. window_s only means something together with a budget.
            "budget": budget,
            "window_s": window_s if budget is not None else None,
        }

    # -- one sweep ----------------------------------------------------------

    def sweep(self) -> list[str]:
        """One poll: emit WAKE lines for new ``to:`` events, then run the
        standing deadline check. Returns the emitted lines. Idempotent per
        cursor epoch: acked events (and escalated posts) never re-emit."""
        state = self._load_state()
        since = state["cursor"] or _EPOCH
        events = self.fabric.read_since(since)
        lines: list[str] = []

        # (1) wake lines, causal order; cursor acks only after flush
        for ev in events:
            if ev.payload.get("to") == self.seat:
                lines.append(f"WAKE {ev.id} {ev.kind} {ev.actor}")
        for line in lines:
            self.emit(line)
        if events:
            state["cursor"] = events[-1].id
            self._save_state(state)

        # (2) escalation: WAKEGRID-001 pure hook → WAKEGRID-002 governed
        # auto-post. Pure-hook path (no config, or mode "off") keeps the 001
        # behavior verbatim — every overdue unclaimed post printed, no kind
        # filter, no cap. Governed path adds the anti-loop kind whitelist
        # (C0-2), the after_s grace past deadline (C1), earliest-deadline-first
        # ordering and the 3/sweep cap (C2/Q4). Anti-loop is double-walled:
        # escalation payloads carry no deadline at all (structural — enforced
        # in events.py), and the whitelist keeps them out of candidates.
        cfg = self._load_escalation_config()
        governed = cfg is not None and self.escalate_mode != "off"
        history = self.fabric.read_since(_EPOCH)
        claimed = {ref for ev in history if ev.kind == "claim" for ref in ev.refs}
        escalated = set(state["escalated"])
        # Idempotency across a crash between append and cursor save: an
        # escalation this station already posted for a post *is* that post's
        # escalation, whatever the cursor says. Without this a sweep that
        # appended and then failed would re-post the same original next sweep.
        posted = (
            {
                ref
                for ev in history
                if ev.kind == "escalation" and ev.actor == f"station/{self.seat}"
                for ref in ev.refs
            }
            if governed
            else set()
        )
        # A refusal must leave an auditable trace, but only
        # once per (original post, re-arm deadline) — the refusal repeats on
        # every sweep while the budget is spent, and the fabric must not fill
        # with duplicates. Derived from the event log, so it is restart-safe
        # and needs no second state file (same seam as the budget count).
        refusal_seen = (
            {
                (ref, ev.payload.get("rearm"))
                for ev in history
                if ev.kind == "escalation-refusal"
                and ev.actor == f"station/{self.seat}"
                for ref in ev.refs
            }
            if governed and self.escalate_mode == "auto"
            else set()
        )
        esc_lines: list[str] = []
        candidates: list[tuple[str, Event, int]] = []  # (deadline, post, overdue_s)
        budget_used, budget_limit, rearm = 0, -1, ""
        if governed and self.escalate_mode == "auto" and cfg.get("budget") is not None:
            budget_used, budget_limit, rearm = self._budget_state(history, cfg)
        refused = 0
        for ev in history:
            if (
                ev.payload.get("to") != self.seat
                or ev.id in claimed
                or ev.id in escalated
                or ev.id in posted
            ):
                continue
            deadline = ev.payload.get("deadline")
            if not isinstance(deadline, str):
                continue  # no deadline
            overdue = self._overdue_seconds(deadline)
            if overdue is None:
                continue  # unparseable / not yet due
            if governed:
                if ev.kind not in _ESCALATABLE_KINDS:
                    continue  # C0-2: policy-layer anti-loop whitelist
                if overdue < cfg["after_s"]:
                    continue  # C1: fire only once now >= deadline + after_s
            candidates.append((deadline, ev, overdue))
        if governed:  # C2: earliest deadline first (parsed), deterministic
            candidates.sort(key=lambda c: (_deadline_key(c[0]), c[1].id))
            candidates = candidates[:_MAX_AUTOPOSTS_PER_SWEEP]
        for deadline, ev, overdue in candidates:
            if budget_limit >= 0 and budget_used >= budget_limit:
                # Budget spent → refuse (not queued, not silently
                # dropped). The post stays a candidate and is retried after the
                # re-arm deadline; the refusal names seat, remaining and rearm.
                refused += 1
                esc_lines.append(
                    f"ESCALATE-REFUSED {ev.id} seat={self.seat} remaining=0 rearm={rearm}"
                )
                key = (ev.id, rearm)
                if key not in refusal_seen:
                    refusal_seen.add(key)
                    # The refusal is an event, not a page — no `to`
                    # (nothing wakes), no `deadline` (nothing re-escalates);
                    # both are structurally rejected in events.py.
                    event = Event(
                        actor=f"station/{self.seat}",
                        kind="escalation-refusal",
                        payload={
                            "seat": self.seat,
                            "remaining": 0,
                            "rearm": rearm,
                            "actor": f"station/{self.seat}",
                            "pid": os.getpid(),
                        },
                        refs=[ev.id],
                        ts=self.now(),
                    )
                    self.fabric.append(event)  # fail-loud: unmarked → retried next sweep
                    esc_lines.append(f"REFUSAL {event.id} {ev.id}")
                continue
            esc_lines.append(f"ESCALATE {ev.id} {deadline}")
            if governed and self.escalate_mode == "auto":
                event = Event(
                    actor=f"station/{self.seat}",
                    kind="escalation",
                    payload={
                        "to": cfg["chain"],
                        "refs": [ev.id],
                        "elapsed": overdue,
                        "actor": f"station/{self.seat}",
                        "pid": os.getpid(),
                    },
                    refs=[ev.id],
                    # the injected clock, so budget windows and event timestamps
                    # cannot disagree (production: now_iso either way)
                    ts=self.now(),
                )
                self.fabric.append(event)  # fail-loud: unmarked → retried next sweep
                esc_lines.append(f"ESCALATION {event.id} {cfg['chain']} {ev.id}")
                escalated.add(ev.id)
                budget_used += 1
            elif governed:  # dry: plan only — fabric and cursor untouched
                esc_lines.append(
                    f"ESCALATE-PLAN {ev.id} -> {cfg['chain']} ({overdue}s overdue) [dry]"
                )
            else:  # pure hook (WAKEGRID-001)
                escalated.add(ev.id)
        for line in esc_lines:
            self.emit(line)
        if escalated - set(state["escalated"]) or refused:
            state["escalated"] = sorted(escalated)
            state["budget_refused"] = state.get("budget_refused", 0) + refused
            self._save_state(state)

        return lines + esc_lines

    def _budget_state(self, history: list[Event], cfg: dict) -> tuple[int, int, str]:
        """``(used, limit, rearm_iso)`` for the current global fixed window.

        The count is **derived from the event log** — every escalation this
        station posted carries ``actor = station/<seat>`` and a timestamp — so
        budget state survives a restart for free and no second state file is
        needed (the "State" seam). ``limit < 0`` means unlimited.
        """
        budget = cfg.get("budget")
        if budget is None:
            return 0, -1, ""
        window_s = cfg["window_s"]
        start, end = _window_bounds(self.now(), window_s)
        used = 0
        for ev in history:
            if ev.kind != "escalation" or ev.actor != f"station/{self.seat}":
                continue
            try:
                ts = datetime.fromisoformat(ev.ts)
            except ValueError:
                continue  # unparseable ts cannot be attributed to a window
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if start <= ts.timestamp() < end:
                used += 1
        return used, budget, datetime.fromtimestamp(end, tz=UTC).isoformat()

    def _past_deadline(self, deadline: str) -> bool:
        return self._overdue_seconds(deadline) is not None

    def _overdue_seconds(self, deadline: str) -> int | None:
        """Seconds past deadline (>= 0), or None if unparseable / not yet due."""
        try:
            due = datetime.fromisoformat(deadline)
        except ValueError:
            return None
        if due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        delta = (datetime.fromisoformat(self.now()) - due).total_seconds()
        return int(delta) if delta >= 0 else None

    # -- run loop -----------------------------------------------------------

    def run(
        self,
        interval: float,
        *,
        once: bool = False,
        watch_dir: str | Path | None = None,
        stop: threading.Event | None = None,
        watch_poll_seconds: float | None = None,
    ) -> None:
        """Sweep on an interval; an optional sentinel watch accelerates sweeps.

        ``once=True`` performs exactly one sweep and returns (cron-composable
        with ``--once``). ``stop`` (test hook) breaks the loop between sweeps.
        """
        from holon.station.watcher import SentinelWatcher

        trigger = threading.Event()
        watcher: SentinelWatcher | None = None
        if watch_dir is not None:
            watcher = SentinelWatcher(watch_dir, trigger, poll_seconds=watch_poll_seconds)
            watcher.start()
        try:
            while True:
                self.sweep()
                if once or (stop is not None and stop.is_set()):
                    return
                _interruptible_wait(trigger, stop, interval)
                if stop is not None and stop.is_set():
                    return
        finally:
            if watcher is not None:
                watcher.stop()
