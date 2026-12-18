"""Dual-run mirror — L1 bridge → fabric shadow events (DUALLANE-001 §2.1).

Daemon-lite: poll the bridge root (station watcher precedent — stdlib only,
scan by stat, never a new dependency) and for every new ``to-<seat>/`` file
append exactly one fabric event::

    kind  = "bridge-mirror"
    payload = {"to": <seat>, "path": <bridge_id>, "sha256": …, "size": …}
    meta  = {"cause": <bridge_id>}     # envelope-level bridge→fabric trace

``bridge_id`` is the file's posix path relative to the bridge root — unique
under the L1 naming convention (``to-<seat>/YYYY-MM-DD_HHMM_<seat>-<topic>.md``).

Idempotency: **the fabric is the dedup ledger.** A file whose ``(bridge_id,
sha256)`` pair already has an event is never mirrored again; re-run mirrors
nothing. A ``bridge_id`` whose sha *changed* (mid-write caught, tamper) is
skipped as STALE with a warning — never silently re-mirrored (the mismatch
surfaces in reconcile instead).

STALE-DRIFT-001 option A (opt-in, ``revision_reanchor=True``): a changed sha is
no longer refused forever — a **new** mirror event carrying ``revision`` and
``supersedes`` is appended, the latest anchor wins in the index, and the fabric
converges to the bridge content. The superseded anchor is never mutated or
deleted (append-only audit trail) and the anti-double-anchor rules still hold:
the settle window applies, the stability guard re-hashes a re-anchor candidate
exactly like a first anchor, and one revision event per ``(bridge_id, sha)`` is
the most the ledger can ever hold. Default off — refusal stays the default.

Stability guard (2026-10-21 incident: a bridge file was anchored twice
10ms apart at 574B→610B — syncthing was still mid-transfer): before a file
is newly anchored it is hashed, re-hashed after ≥ ``stability`` seconds,
and anchored only when both hashes agree. Content that moved inside the
window is deferred to the next sweep (``deferred-unstable`` log line) —
never anchored half-written.

Zero-disruption guarantee (§2.4): the bridge root is only ever ``stat``-ed
and ``read``. Mirror never writes, renames, or deletes anything under it,
never mutates existing fabric events, and bridge consumers are untouched.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import signal
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from holon.substrate.events import Event, now_iso
from holon.substrate.fabric import Fabric

#: Default traffic class: everything the L1 bridge delivers (all seats).
DEFAULT_PATTERN = "to-*/*"

#: Fabric event kind owned by this module (see holon.substrate.events).
MIRROR_KIND = "bridge-mirror"

#: Actor for all mirror writes — the Q1 utility seat (registry/dualrun.json).
DUALRUN_ACTOR = "dualrun"

#: Bridge traffic dirs: ``to-<seat>/`` (inbox protocol convention).
_SEAT_DIR = re.compile(r"^to-(?P<seat>[^/\s]+)/(?P<rest>.+)$")

#: L1 inbox filename prefix: ``YYYY-MM-DD_HHMM_<seat>-<topic>.md``, plus the
#: historical ``_HHMx`` variant (final minute digit written as ``x``).
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})_\d{3}[0-9x]_")

#: Grace window: files modified more recently than this are "pending"
#: (possibly mid-write by the L1 producer) and deferred to the next sweep.
DEFAULT_SETTLE_SECONDS = 2.0

#: Stability guard (2026-10-21 double-anchor incident): a file about to be
#: newly anchored is hashed, re-hashed after at least this many seconds, and
#: anchored only when both hashes agree; otherwise deferred (deferred-unstable).
DEFAULT_STABILITY_SECONDS = 2.0

_EPOCH_MIRROR = "0001-01-01T00:00:00+00:00"


class DualrunError(ValueError):
    """Raised for bad dualrun invocation or corrupt runtime state."""


@dataclass(frozen=True)
class BridgeFile:
    """One settled bridge file, keyed by its bridge_id (posix relpath)."""

    bridge_id: str
    seat: str
    sha256: str
    size: int
    mtime_ns: int


@dataclass
class SweepResult:
    """One mirror sweep's accounting (rolling counts, Q2)."""

    mirrored: list[str] = field(default_factory=list)  # bridge_ids mirrored
    skipped: int = 0  # already mirrored (idempotent re-run)
    stale: list[str] = field(default_factory=list)  # sha changed: refused
    pending: list[str] = field(default_factory=list)  # within settle window
    unstable: list[str] = field(default_factory=list)  # sha moved in guard: deferred
    no_date_prefix: list[str] = field(default_factory=list)  # rolling mode: no YYYY-MM-DD_HHMM_ prefix
    reanchored: list[str] = field(default_factory=list)  # option A: re-anchored after drift

    @property
    def total_seen(self) -> int:
        return (
            len(self.mirrored)
            + self.skipped
            + len(self.stale)
            + len(self.pending)
            + len(self.unstable)
            + len(self.reanchored)
        )


def sha256_file(path: str | Path) -> str:
    """Content hash of one file (streamed; bridge files are small but stay safe)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _window_date(path: Path) -> str:
    """Report-date of one bridge file: filename prefix, else UTC mtime date.

    Single parsing authority shared with reconcile — a file's window is its
    ``YYYY-MM-DD_HHMM_`` filename prefix (L1 inbox convention), falling back
    to UTC mtime only when the prefix is absent. This is the *report-date*
    authority (reconcile): a prefix-less file still wants a date, so the mtime
    fallback stays. The rolling mirror *window filter* is stricter and does NOT
    use this helper — it uses ``_DATE_PREFIX`` directly and excludes a
    prefix-less file (no calendar month to judge) rather than bucket it by
    mtime. The two semantics differ on purpose; do not "unify" them.
    """
    m = _DATE_PREFIX.match(path.name)
    if m is not None:
        return m.group(1)
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).strftime("%Y-%m-%d")


def rolling_months(n: int, now: datetime) -> list[str]:
    """Trailing ``n`` calendar months ending at ``now``'s month, oldest first.

    Calendar arithmetic, never day subtraction: ``n=1`` on 2026-01-31 yields
    ``['2026-01']``; ``n=3`` on 2026-12-31 yields ``['2026-10', '2026-11',
    '2026-12']``; ``n=3`` on 2027-01-15 yields ``['2026-11', '2026-12',
    '2027-01']``. ``n <= 0`` is a caller error (fail loud, NB-8 precedent).
    """
    if n <= 0:
        raise DualrunError(f"rolling-months must be >= 1 (got {n})")
    year, month = now.year, now.month
    out: list[str] = []
    for back in range(n - 1, -1, -1):
        m = month - back
        y = year
        while m <= 0:
            m += 12
            y -= 1
        out.append(f"{y:04d}-{m:02d}")
    return out


def scan_bridge(
    bridge_root: str | Path,
    pattern: str = DEFAULT_PATTERN,
    *,
    settle: float = DEFAULT_SETTLE_SECONDS,
    now_ns: int | None = None,
    months: list[str] | set[str] | frozenset[str] | None = None,
) -> tuple[list[BridgeFile], list[str], list[str]]:
    """Scan the bridge root for settled traffic files matching ``pattern``.

    Returns ``(files, pending, no_date_prefix)``. ``pending`` are
    bridge-relative paths seen but within the settle window (treated as
    possibly mid-write; deferred, never skipped). Non-``to-<seat>/`` paths and
    hidden files are not bridge traffic and are ignored. When ``months`` is
    given, only files whose ``YYYY-MM`` — from the ``YYYY-MM-DD_HHMM_``
    line-leading filename prefix — is in the set enter the scan surface;
    everything else is outside the window and never touched. A file with no
    such prefix is excluded from the rolling window AND recorded in
    ``no_date_prefix`` (observable, never a silent drop). Read-only: stat +
    read, nothing else.

    Window classification here deliberately differs from ``_window_date``:
    that helper is the reconcile report-date authority and falls back to UTC
    mtime for prefix-less files (a report date is still wanted); the rolling
    mirror window is strict — a file with no line-leading date prefix has no
    calendar month to judge, so it is excluded rather than bucketed by mtime
    (which caused the 866-file archive backfill — see G2 review 5b). Do NOT
    "fix" the two back into agreement: the semantics differ on purpose.
    """
    root = Path(bridge_root)
    if not root.is_dir():
        raise DualrunError(f"bridge root not found: {root}")
    cutoff_ns = (now_ns if now_ns is not None else time.time_ns()) - int(settle * 1e9)
    files: list[BridgeFile] = []
    pending: list[str] = []
    no_date_prefix: list[str] = []
    for path in sorted(root.glob("*/*")):
        rel = path.relative_to(root).as_posix()
        m = _SEAT_DIR.match(rel)
        if m is None or path.name.startswith("."):
            continue  # not bridge traffic
        if not fnmatch.fnmatchcase(rel, pattern):
            continue
        try:
            st = path.stat()
        except OSError:
            continue  # vanished mid-scan: next sweep decides
        if not path.is_file():
            continue
        if months is not None:
            m_date = _DATE_PREFIX.match(path.name)
            if m_date is None:
                # No line-leading date prefix: strict window has no month to
                # judge it by, so exclude it (never bucket it by mtime) — but
                # record it, so the exclusion is observable, not silent.
                no_date_prefix.append(rel)
                continue
            if m_date.group(1)[:7] not in months:
                continue  # outside the rolling window: never enters the surface
        if st.st_mtime_ns > cutoff_ns:
            pending.append(rel)
            continue
        files.append(
            BridgeFile(
                bridge_id=rel,
                seat=m.group("seat"),
                sha256=sha256_file(path),
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
            )
        )
    return files, pending, no_date_prefix


class BridgeMirror:
    """Mirror daemon-lite over one bridge root → one fabric."""

    def __init__(
        self,
        fabric: Fabric,
        bridge_root: str | Path,
        *,
        pattern: str = DEFAULT_PATTERN,
        # Named ``_n`` on purpose: the module-level ``rolling_months(n, now)``
        # helper would otherwise be shadowed by this parameter inside
        # ``__init__`` (a call would silently receive the int).
        rolling_months_n: int | None = None,
        actor: str = DUALRUN_ACTOR,
        state_root: str | Path | None = None,
        settle: float = DEFAULT_SETTLE_SECONDS,
        stability: float = DEFAULT_STABILITY_SECONDS,
        revision_reanchor: bool = False,
        max_revisions: int | None = None,
        emit=None,
        now: Callable[[], str] = now_iso,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if stability < 0:
            raise DualrunError(
                f"stability must be >= 0 (got {stability}); 0 disables the guard"
            )
        if rolling_months_n is not None and rolling_months_n <= 0:
            raise DualrunError(
                f"rolling-months must be >= 1 (got {rolling_months_n})"
            )
        if max_revisions is not None and (
            not isinstance(max_revisions, int)
            or isinstance(max_revisions, bool)
            or max_revisions < 1
        ):
            raise DualrunError(
                f"max-revisions must be an int >= 1 (got {max_revisions!r}); "
                "omit it for unlimited"
            )
        self.fabric = fabric
        self.bridge_root = Path(bridge_root)
        self.pattern = pattern
        self.rolling_months_n = rolling_months_n
        self.actor = actor
        self.settle = settle
        self.stability = stability
        self.revision_reanchor = revision_reanchor
        self.max_revisions = max_revisions
        self.emit = print if emit is None else emit
        self._stale_seen: dict[str, str] = {}
        self.now = now
        self.sleep = sleep
        self.state_path = (
            Path(state_root) if state_root is not None else fabric.repo_path
        ) / "registry" / "dualrun" / "state.json"

    # -- dedup ledger (the fabric itself) ----------------------------------

    def mirrored_index(self) -> dict[str, str]:
        """All existing mirror events: ``bridge_id → sha256`` (latest wins)."""
        index: dict[str, str] = {}
        for ev in self.fabric.read_since(_EPOCH_MIRROR):
            if ev.kind != MIRROR_KIND:
                continue
            bridge_id = ev.payload.get("path")
            sha = ev.payload.get("sha256")
            if isinstance(bridge_id, str) and isinstance(sha, str):
                index[bridge_id] = sha
        return index

    def anchor_ledger(self) -> dict[str, dict]:
        """All mirror events: ``bridge_id → {sha256, event_id, revisions}``.

        Latest event wins (chain order), same pairing as ``mirrored_index``;
        ``revisions`` counts how many anchors exist for the path, which is what
        an option-A re-anchor numbers itself from.
        """
        out: dict[str, dict] = {}
        for ev in self.fabric.read_since(_EPOCH_MIRROR):
            if ev.kind != MIRROR_KIND:
                continue
            bridge_id = ev.payload.get("path")
            sha = ev.payload.get("sha256")
            if not isinstance(bridge_id, str) or not isinstance(sha, str):
                continue
            prior = out.get(bridge_id)
            out[bridge_id] = {
                "sha256": sha,
                "event_id": ev.id,
                "revisions": (prior["revisions"] + 1) if prior else 1,
            }
        return out

    # -- one sweep -----------------------------------------------------------

    def sweep(self) -> SweepResult:
        """Mirror every new settled file; idempotent per ``(bridge_id, sha)``.

        Stability guard: a file this sweep would newly anchor is re-hashed
        after ``stability`` seconds and anchored only when both hashes agree
        (``deferred-unstable`` otherwise — the producer may still be writing;
        2026-10-21 double-anchor incident). One batch wait per sweep ages
        every candidate ≥ the stability window.
        """
        files, pending, no_date_prefix = scan_bridge(
            self.bridge_root,
            self.pattern,
            settle=self.settle,
            months=(
                rolling_months(self.rolling_months_n, datetime.fromisoformat(self.now()))
                if self.rolling_months_n is not None
                else None
            ),
        )
        ledger = self.anchor_ledger()
        index = {bid: anchor["sha256"] for bid, anchor in ledger.items()}
        result = SweepResult(pending=pending, no_date_prefix=no_date_prefix)
        if result.no_date_prefix:
            # Observable, non-fatal: prefix-less files are excluded from the
            # rolling window (never silently dropped — G2 review 5b).
            # Count only, never the path list: this sweeps every 30s and the
            # live bridge carries 1058 prefix-less files, so listing them would
            # append ~220MB/day to mirror.log. The paths stay reachable via
            # SweepResult.no_date_prefix for callers that need to inspect them.
            self.emit(f"excluded-no-date-prefix {len(result.no_date_prefix)} file(s)")

        # Phase 1 — stability guard on files about to be anchored: first anchors
        # always, re-anchors only under option A (a changed file must pass the
        # same double-hash guard as a new one — 2026-10-21 incident).
        revise = (
            [
                bf
                for bf in files
                if bf.bridge_id in index and index[bf.bridge_id] != bf.sha256
            ]
            if self.revision_reanchor
            else []
        )
        if self.stability > 0:
            fresh = [bf for bf in files if bf.bridge_id not in index]
            guarded = fresh + revise
            stable: list[BridgeFile] = []
            if guarded:
                self.sleep(self.stability)
            for bf in guarded:
                try:
                    second = sha256_file(self.bridge_root / bf.bridge_id)
                except OSError:
                    second = ""  # vanished mid-guard: defer, next sweep decides
                if second == bf.sha256:
                    stable.append(bf)
                else:
                    result.unstable.append(bf.bridge_id)
                    self.emit(f"deferred-unstable {bf.bridge_id}")
            stable_ids = {bf.bridge_id for bf in stable}
            anchor_ids = stable_ids & {bf.bridge_id for bf in fresh}
            reanchor_ids = stable_ids & {bf.bridge_id for bf in revise}
        else:
            anchor_ids = {
                bf.bridge_id for bf in files if bf.bridge_id not in index
            }
            reanchor_ids = {bf.bridge_id for bf in revise}

        # Phase 2 — idempotent ledger pass (dedup semantics unchanged).
        # STALE-DRIFT-001 option B: a per-file signal once per content change,
        # instead of only the recurring aggregate count (ids were unrecoverable
        # from the log). Rebuilt from this sweep, so repaired or out-of-window
        # files drop out and a later change re-emits.
        prev_stale = self._load_state().get("stale_seen", {})
        stale_seen: dict[str, str] = {}
        for bf in files:
            known = index.get(bf.bridge_id)
            if known == bf.sha256:
                result.skipped += 1
                continue
            if known is not None:
                anchor = ledger[bf.bridge_id]
                revision = anchor["revisions"] + 1
                capped = (
                    self.max_revisions is not None and revision > self.max_revisions
                )
                if bf.bridge_id in reanchor_ids and not capped:
                    # STALE-DRIFT-001 option A: converge instead of refusing
                    # forever. Append-only: the superseded anchor stays in the
                    # ledger and the new event cites it (refs + supersedes).
                    event = Event(
                        actor=self.actor,
                        kind=MIRROR_KIND,
                        ts=self.now(),
                        payload={
                            "to": bf.seat,
                            "path": bf.bridge_id,
                            "sha256": bf.sha256,
                            "size": bf.size,
                            "revision": revision,
                            "supersedes": anchor["event_id"],
                        },
                        meta={
                            "cause": bf.bridge_id,
                            "source": "l1-bridge",
                            "revision": revision,
                        },
                        refs=[anchor["event_id"]],
                    )
                    self.fabric.append(event)
                    index[bf.bridge_id] = bf.sha256
                    result.reanchored.append(bf.bridge_id)
                    self.emit(f"REANCHOR {bf.bridge_id} {event.id[:8]} rev={revision}")
                    continue
                if bf.bridge_id in reanchor_ids and capped:
                    self.emit(
                        f"reanchor-cap {bf.bridge_id} revisions={anchor['revisions']} "
                        f"cap={self.max_revisions}"
                    )
                result.stale.append(bf.bridge_id)
                stale_seen[bf.bridge_id] = bf.sha256
                if prev_stale.get(bf.bridge_id) != bf.sha256:
                    self.emit(
                        f"stale {bf.bridge_id} anchored {known[:12]}… "
                        f"-> current {bf.sha256[:12]}…"
                    )
                continue
            if bf.bridge_id not in anchor_ids:
                continue  # deferred-unstable this round; retried next sweep
            event = Event(
                actor=self.actor,
                kind=MIRROR_KIND,
                ts=self.now(),
                payload={
                    "to": bf.seat,
                    "path": bf.bridge_id,
                    "sha256": bf.sha256,
                    "size": bf.size,
                },
                meta={"cause": bf.bridge_id, "source": "l1-bridge"},
            )
            self.fabric.append(event)
            index[bf.bridge_id] = bf.sha256
            result.mirrored.append(bf.bridge_id)
            self.emit(f"MIRROR {bf.bridge_id} {event.id[:8]}")
        self._stale_seen = stale_seen
        self._bump_state(result)
        return result

    # -- rolling state (Q2) --------------------------------------------------

    def _load_state(self) -> dict:
        if not self.state_path.is_file():
            return {"last_run": None, "by_day": {}, "stale_seen": {}}
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise DualrunError(f"corrupt dualrun state {self.state_path}: {exc}") from exc
        if not isinstance(data.get("by_day"), dict):
            raise DualrunError(f"corrupt dualrun state {self.state_path}: by_day not a dict")
        stale_seen = data.get("stale_seen", {})
        if not isinstance(stale_seen, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in stale_seen.items()
        ):
            raise DualrunError(
                f"corrupt dualrun state {self.state_path}: stale_seen not dict[str, str]"
            )
        data["stale_seen"] = stale_seen
        return data

    def _bump_state(self, result: SweepResult) -> None:
        """Atomic rolling-counter bump (tmp + os.replace — station precedent)."""
        day = self.now()[:10]
        state = self._load_state()
        state["stale_seen"] = getattr(self, "_stale_seen", {})
        bucket = state["by_day"].setdefault(
            day,
            {"mirrored": 0, "skipped": 0, "stale": 0, "pending": 0,
             "unstable": 0, "no_date_prefix": 0, "reanchored": 0, "sweeps": 0},
        )
        bucket["mirrored"] += len(result.mirrored)
        bucket["skipped"] += result.skipped
        bucket["stale"] += len(result.stale)
        bucket["pending"] += len(result.pending)
        # .get: buckets persisted before the stability guard lack the key
        bucket["unstable"] = bucket.get("unstable", 0) + len(result.unstable)
        # .get: buckets persisted before the rolling window lack the key. Counting
        # the exclusions makes the window's blind spot trendable, not just logged.
        bucket["no_date_prefix"] = bucket.get("no_date_prefix", 0) + len(result.no_date_prefix)
        bucket["reanchored"] = bucket.get("reanchored", 0) + len(result.reanchored)
        bucket["sweeps"] += 1
        state["last_run"] = self.now()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(".state.json.tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.state_path)

    # -- poll loop ------------------------------------------------------------

    def run(self, interval: float, *, once: bool = False) -> None:
        """Poll loop (station discipline): sweep, sleep, repeat.

        ``once`` runs a single sweep and exits (cron-composable). Ctrl-C is a
        quiet, clean exit — pipeline-friendly.
        """
        stop = threading.Event()

        def _sigint(_sig, _frame):  # pragma: no cover - signal path
            stop.set()

        old = signal.signal(signal.SIGINT, _sigint)
        try:
            while True:
                result = self.sweep()
                self.emit(
                    f"sweep: mirrored={len(result.mirrored)} skipped={result.skipped} "
                    f"stale={len(result.stale)} pending={len(result.pending)} "
                    f"unstable={len(result.unstable)} "
                    f"no_date_prefix={len(result.no_date_prefix)} "
                    f"reanchored={len(result.reanchored)}"
                )
                if once or stop.is_set():
                    return
                # sliced waits keep Ctrl-C responsive without a watcher thread
                deadline = time.monotonic() + interval
                while not stop.is_set() and time.monotonic() < deadline:
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                if stop.is_set():
                    return
        finally:
            signal.signal(signal.SIGINT, old)
