"""Fabric — append-only event store over local git (one event = one commit).

Pure local git plumbing via subprocess; no network. See SUBSTRATE-001.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .events import Event, SubstrateError


class FabricInitError(SubstrateError):
    """Raised when ``Fabric.init()`` cannot guarantee ``repo_path`` repo isolation.

    Covers: ``git init`` failure, or a post-init ``--git-dir`` that is not a
    direct child of ``repo_path`` (environment hijack, e.g. leaked ``GIT_DIR``).
    """


class Fabric:
    """Git-backed append-only event log rooted at ``repo_path``."""

    def __init__(self, repo_path: str | Path) -> None:
        self.repo_path = Path(repo_path)

    # -- git plumbing ------------------------------------------------------

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.repo_path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise SubstrateError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def init(self) -> None:
        """Ensure ``repo_path`` is its own git repository, isolated from parents.

        FABRIC-002 (issue #14): if ``repo_path/.git`` does not exist we must NOT
        let git's upward discovery bind us to an enclosing repository — events
        would then be committed into the outer repo. So: init with cwd pinned
        to ``repo_path``, then assert the resolved ``--git-dir`` is a direct
        child of ``repo_path``; anything else is a hijack → ``FabricInitError``.
        If ``repo_path/.git`` already exists (dir or worktree-style file), we
        proceed as before.
        """
        self.repo_path.mkdir(parents=True, exist_ok=True)
        if not (self.repo_path / ".git").exists():
            # Never rely on `git rev-parse` discovery here: inside a nested dir
            # it would succeed against the outer repo and skip the init.
            result = subprocess.run(
                ["git", "init", "-q"],
                cwd=str(self.repo_path),
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                raise FabricInitError(
                    f"git init failed in {self.repo_path}: {result.stderr.strip()}"
                )
            git_dir = self._resolved_git_dir()
            repo_root = self.repo_path.resolve()
            if git_dir.parent != repo_root:
                raise FabricInitError(
                    f"repo isolation violated for {repo_root}: resolved git dir "
                    f"{git_dir} is not a direct child of it (environment redirect "
                    "such as GIT_DIR?); refusing to commit events elsewhere"
                )
        self._git("config", "user.name", "holon-substrate")
        self._git("config", "user.email", "substrate@holon.local")

    def _resolved_git_dir(self) -> Path:
        """Absolute, symlink-resolved path of the git dir git would use here."""
        out = self._git("rev-parse", "--git-dir")
        git_dir = Path(out)
        if not git_dir.is_absolute():
            git_dir = self.repo_path / git_dir
        return git_dir.resolve()

    # -- append / replay ---------------------------------------------------

    def append(self, event: Event) -> Path:
        """Write the event file and commit it. Returns the event file path."""
        rel_dir = event.ts[:7].replace("-", "")  # yyyymm
        rel_path = f"events/{rel_dir}/{event.id}.json"
        path = self.repo_path / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(event.to_dict(), indent=2, sort_keys=True) + "\n")
        self._git("add", rel_path)
        self._git("commit", "-q", "-m", f"event: {event.kind} {event.id[:8]}")
        return path

    def _all_events(self) -> list[Event]:
        events: list[Event] = []
        root = self.repo_path / "events"
        if not root.is_dir():
            return events
        for path in sorted(root.rglob("*.json")):
            events.append(Event.from_dict(json.loads(path.read_text())))
        return events

    def _chain_sort(self, events: list[Event]) -> list[Event]:
        """Replay order: ts monotonic, refs before their dependents (chain order)."""
        by_id = {ev.id: ev for ev in events}
        indegree = {ev.id: 0 for ev in events}
        children: dict[str, list[str]] = {ev.id: [] for ev in events}
        for ev in events:
            for ref in ev.refs:
                if ref in by_id:
                    indegree[ev.id] += 1
                    children[ref].append(ev.id)
        ready = sorted(
            (ev for ev in events if indegree[ev.id] == 0), key=lambda e: e.ts
        )
        order: list[Event] = []
        import heapq

        heap = [(ev.ts, ev.id) for ev in ready]
        heapq.heapify(heap)
        while heap:
            _, eid = heapq.heappop(heap)
            ev = by_id[eid]
            order.append(ev)
            for child in children[eid]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(heap, (by_id[child].ts, child))
        if len(order) != len(events):
            raise SubstrateError("event graph contains a cycle")
        return order

    def read_since(self, since: str) -> list[Event]:
        """Replay events in chain order after ``since`` (an event id or an ISO8601 ts)."""
        events = self._all_events()
        ordered = self._chain_sort(events)
        is_id = False
        try:
            import uuid as _uuid

            _uuid.UUID(since)
            is_id = True
        except ValueError:
            pass
        if is_id:
            idx = next((i for i, ev in enumerate(ordered) if ev.id == since), None)
            if idx is None:
                raise SubstrateError(f"unknown event id: {since}")
            return ordered[idx + 1 :]
        return [ev for ev in ordered if ev.ts > since]

    def verify(self) -> None:
        """Check every ref points to an existing event and ts is monotonic in chain order."""
        events = self._all_events()
        by_id = {ev.id for ev in events}
        for ev in events:
            for ref in ev.refs:
                if ref not in by_id:
                    raise SubstrateError(
                        f"event {ev.id[:8]} refs missing event {ref[:8]}"
                    )
        ordered = self._chain_sort(events)
        for prev, cur in zip(ordered, ordered[1:]):
            if cur.ts < prev.ts:
                raise SubstrateError(
                    f"ts not monotonic: {cur.id[:8]} ({cur.ts}) < {prev.id[:8]} ({prev.ts})"
                )
