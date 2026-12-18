"""Sentinel watcher — the wake side-channel cache (WAKEGRID-001 §2.2).

Stdlib polling (G1 decision Q1: zero new dependencies; 1s latency is fine at
our scale — swap for inotify/`watchdog` later only if P0 loops demand it).

Contract:
- producers MAY drop ``<event-id>.wake`` sentinel files into the watch dir;
- a new or changed sentinel is only ever a **hint to poll now** — never the
  event itself (contents are not read; the fabric poll is the sole source);
- deleting sentinels is inert: deletion never triggers, and the interval poll
  guarantees delivery regardless (wake = cache, poll = correctness).
"""
from __future__ import annotations

import threading
from pathlib import Path

WATCH_POLL_SECONDS = 1.0


class SentinelWatcher:
    """Watch a directory for ``*.wake`` sentinels; set ``trigger`` on appearance.

    The watcher never reads, writes, or deletes sentinel files — it only
    stats them (name, mtime_ns, size). A sentinel fires at most once per
    (name, signature); a re-dropped sentinel with a new mtime fires again.
    """

    def __init__(
        self,
        watch_dir: str | Path,
        trigger: threading.Event,
        poll_seconds: float | None = None,
    ) -> None:
        self._dir = Path(watch_dir)
        self._trigger = trigger
        self._poll = WATCH_POLL_SECONDS if poll_seconds is None else poll_seconds
        self._known: dict[str, tuple[int, int]] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _scan(self) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        if self._dir.is_dir():
            for path in sorted(self._dir.glob("*.wake")):
                try:
                    st = path.stat()
                except OSError:
                    continue  # sentinel vanished mid-scan: deletion is inert
                out[path.name] = (st.st_mtime_ns, st.st_size)
        return out

    def _tick(self) -> None:
        current = self._scan()
        if any(self._known.get(name) != sig for name, sig in current.items()):
            self._trigger.set()
        self._known = current

    def _loop(self) -> None:
        while not self._stop.wait(self._poll):
            self._tick()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="holon-station-watch", daemon=True
        )
        self._thread.start()

    def stop(self, join_timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=join_timeout)
            self._thread = None
