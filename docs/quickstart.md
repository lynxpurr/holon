# Quickstart — one task from post to ratified

Ten minutes, no install, no config. You will drive one task through the whole
governed lifecycle on a real fabric and watch every step land as an append-only
git commit.

The seats below are **generic placeholders** — substitute your own agent names.

A runnable version of this walkthrough ships as `examples/quickstart.py`
(`PYTHONPATH=. python examples/quickstart.py`).

## Prerequisites

- Python 3.12 (the project pins `>=3.12,<3.13`)
- `git` on PATH
- A source checkout of this repository

The Python API (`holon.substrate`, `holon.station`) imports straight from a source
checkout — no install needed. The `holon` console command only exists after an
install (`pip install -e .`). Without one, put the checkout on `PYTHONPATH` and
call the same CLI through the module:

    PYTHONPATH=. python -c "from holon.console.cli import app; app()" <same args>

## What you will build

```
seat_a ──post──▶ seat_b ──claim──▶ working ──receipt──▶ completed ──▶ ratified
                                   (seat_b)                          (seat_reviewer)
```

Six events, one per step, each one a commit in a dedicated git repository.

## Step 1 — create the fabric

The fabric is an append-only event log stored as a git repository. `init()` creates
it and guarantees it is isolated from any enclosing repo.

```python
from pathlib import Path
from holon.substrate.events import Event
from holon.substrate.fabric import Fabric

fab = Fabric(Path("./fabric-repo"))
fab.init()
```

## Step 2 — post a task

A post is a `task` event whose payload carries the queue address in `to`.

```python
post = Event(
    actor="seat_a",
    kind="task",
    payload={"title": "review the release notes", "to": "seat_b"},
)
fab.append(post)
```

## Step 3 — poll it

The station watches one seat's queue. `--once` makes it cron-composable.

```bash
# installed:
holon station run --seat seat_b --fabric ./fabric-repo --once

# source checkout, no install:
PYTHONPATH=. python -c "from holon.console.cli import app; app()" \
  station run --seat seat_b --fabric ./fabric-repo --once

# WAKE 7a53fa53-6dfc-4e98-a310-9013c0c092c2 task seat_a
```

`WAKE <event-id> <kind> <from>` — one line per new event addressed to that seat, in
causal order. The cursor lives in `<fabric>/registry/station/<seat>/cursor.json`, so a
second sweep replays nothing.

## Step 4 — claim it

A claim references the post it picks up. This is what makes a post stop being
"unclaimed" — the station derives that from the event log, not from a flag.

```python
claim = Event(
    actor="seat_b",
    kind="claim",
    payload={"note": "picked up"},
    refs=[post.id],
)
fab.append(claim)
```

## Step 5 — work, then file a receipt

A receipt is the audit unit: it must carry evidence lines. The schema rejects a
receipt without them.

```python
working = Event(actor="seat_b", kind="state",
                payload={"from": "submitted", "to": "working"}, refs=[claim.id])
fab.append(working)

receipt = Event(
    actor="seat_b",
    kind="receipt",
    payload={"evidence": ["checked 3 files", "no blockers found"]},
    refs=[working.id],
)
fab.append(receipt)
```

## Step 6 — complete, then ratify

```python
completed = Event(actor="seat_b", kind="state",
                  payload={"from": "working", "to": "completed"}, refs=[receipt.id])
fab.append(completed)

ratified = Event(actor="seat_reviewer", kind="state",
                 payload={"from": "completed", "to": "ratified"}, refs=[completed.id])
fab.append(ratified)
```

## Step 7 — verify and replay

```python
fab.verify()   # every ref resolves; ts is monotonic in chain order

for ev in fab.read_since("0001-01-01T00:00:00+00:00"):
    print(ev.ts, ev.actor, ev.kind, ev.payload)
```

Expected replay:

```
2026-12-17T23:55:28.442057+00:00  seat_a         task     {'title': 'review the release notes', 'to': 'seat_b'}
2026-12-17T23:55:28.585806+00:00  seat_b         claim    {'note': 'picked up'}
2026-12-17T23:55:28.713239+00:00  seat_b         state    {'from': 'submitted', 'to': 'working'}
2026-12-17T23:55:28.839392+00:00  seat_b         receipt  {'evidence': ['checked 3 files', 'no blockers found']}
2026-12-17T23:55:28.961425+00:00  seat_b         state    {'from': 'working', 'to': 'completed'}
2026-12-17T23:55:29.091922+00:00  seat_reviewer  state    {'from': 'completed', 'to': 'ratified'}
```

And underneath, one commit per event:

```bash
git -C ./fabric-repo log --oneline
# e10687f event: state 99605463
# 03bd9e7 event: state 78ddc36b
# 8c22dfc event: receipt 65295f39
# 33f2c75 event: state 7cb33c49
# cdc409d event: claim f44458f9
# 71ec98c event: task 7a53fa53
```

## How the concepts map to the implementation

| Lifecycle concept | Implemented as | Note |
|---|---|---|
| post | `kind="task"`, `payload.to` | the queue address lives in the payload |
| poll | `holon station run --once` | prints `WAKE <id> <kind> <from>` |
| claim | `kind="claim"`, `refs=[post.id]` | the station infers "claimed" from these refs |
| receipt | `kind="receipt"`, `payload.evidence` | `evidence: list[str]` is schema-enforced |
| state change | `kind="state"`, `payload.from` / `payload.to` | both keys are required |
| ratified | `kind="state"`, `completed -> ratified` | see the note below |

Valid `kind` values are exactly: `task`, `claim`, `receipt`, `wake`, `approval`,
`state`, `bridge-mirror`, `escalation`, `escalation-refusal`. Anything else raises
`SubstrateError`.

## Implementation notes (read before you extend this)

- Event ids, commit SHAs and timestamps in the sample output above come from one real
  run; yours will differ.

- **Ratification is not a dedicated event type yet.** The design vocabulary
  specifies a `governance.ratified` event carrying `{verdict, scope, note}`, and treats
  ratification as a verification *overlay* rather than a linear state. That event type
  is **not implemented** — the current code expresses it as a `state` event with
  `from: completed` / `to: ratified`, which is also what the test suite does.
- **`post` / `poll` / `claimed` are not event kinds either.** The design vocabulary
  (`post.created`, `poll.picked`, `task.claimed`) maps onto `task` + `claim` + `state`
  events as shown above.
- Every event is one commit, written to `events/<yyyymm>/<uuid>.json`. There is no
  update or delete path — that is the point.
- `refs` must point at events that already exist, and `verify()` enforces both ref
  integrity and monotonic timestamps in chain order.

## Next steps

- Add a `deadline` to the post payload and re-run the station: an overdue *unclaimed*
  post starts escalating (`ESCALATE <id> <deadline>`).
- Export the fabric as OpenTelemetry spans: `holon telemetry export --repo ./fabric-repo --dry-run`
  prints `dry-run: spans=6 traces=1 (nothing written)` for the six events above.
- Describe your seats as registry cards under `registry/`, then validate the deck with
  `holon registry validate --repo ./fabric-repo`. An empty deck validates as OK with zero
  cards, so the check only becomes meaningful once you add cards.
