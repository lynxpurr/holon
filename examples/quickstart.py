"""Holon quickstart — one task from post to ratified.

Run from the repository root (no install needed):

    PYTHONPATH=. python examples/quickstart.py

Then poll the queue the way a seat would:

    PYTHONPATH=. python -c "from holon.console.cli import app; app()" \
      station run --seat seat_b --fabric ./fabric-repo --once

Walkthrough: docs/quickstart.md
"""
from __future__ import annotations

from pathlib import Path

from holon.substrate.events import Event
from holon.substrate.fabric import Fabric

FABRIC = Path("./fabric-repo")


def main() -> None:
    fab = Fabric(FABRIC)
    fab.init()

    post = Event(
        actor="seat_a",
        kind="task",
        payload={"title": "review the release notes", "to": "seat_b"},
    )
    fab.append(post)
    print(f"1 post      {post.id[:8]}  seat_a -> seat_b   {post.payload['title']}")

    claim = Event(
        actor="seat_b",
        kind="claim",
        payload={"note": "picked up"},
        refs=[post.id],
    )
    fab.append(claim)
    print(f"2 claim     {claim.id[:8]}  seat_b claims the post")

    working = Event(
        actor="seat_b",
        kind="state",
        payload={"from": "submitted", "to": "working"},
        refs=[claim.id],
    )
    fab.append(working)
    print(f"3 state     {working.id[:8]}  submitted -> working")

    receipt = Event(
        actor="seat_b",
        kind="receipt",
        payload={"evidence": ["checked 3 files", "no blockers found"]},
        refs=[working.id],
    )
    fab.append(receipt)
    print(f"4 receipt   {receipt.id[:8]}  evidence recorded")

    completed = Event(
        actor="seat_b",
        kind="state",
        payload={"from": "working", "to": "completed"},
        refs=[receipt.id],
    )
    fab.append(completed)
    print(f"5 state     {completed.id[:8]}  working -> completed")

    ratified = Event(
        actor="seat_reviewer",
        kind="state",
        payload={"from": "completed", "to": "ratified"},
        refs=[completed.id],
    )
    fab.append(ratified)
    print(f"6 ratified  {ratified.id[:8]}  completed -> ratified (overlay)")

    fab.verify()
    print("\nverify(): OK - every ref resolves, ts monotonic in chain order\n")

    for ev in fab.read_since("0001-01-01T00:00:00+00:00"):
        print(f"{ev.ts}  {ev.actor:<14} {ev.kind:<8} {ev.payload}")


if __name__ == "__main__":
    main()
