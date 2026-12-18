# SPEC: WAKEGRID-001 — v0.2 slice B (MVP): station watcher + poll fallback

> Status: IMPLEMENTED — merged 2026-10-10.
> Ledger-sync 2026-11-29: header previously read "Gates: G1 → G2 pending" — stale at merge time;
> no separate G2 verdict recorded in repo (merge into develop followed the batch pipeline:
> independent verification → PR → batch merge).
> Milestone: v0.2 slice B, **一周完工令 critical path**（截止 10-16 EOD）
> Design input: 两层时效模型 · 防线机制化

## 1. Goal

Make cross-agent timeliness structural: a per-seat `station` watcher process that notices new
fabric events for its seat fast (wake), while degrading safely to periodic polling (cache lossy
→ correctness unchanged). MVP only — advanced wake policies and cross-network transports are OUT.

## 2. Scope (MVP only)

1. **`holon station` CLI subcommand** (`holon/console/cli.py` + `holon/station/`):
   - `holon station run --seat <id> [--fabric <repo>] [--interval 30s] [--once] [--watch <dir>]`
   - Loop: **poll** fabric for events addressed `to: <seat>` since last cursor → for each, print
     a wake line (`WAKE <event-id> <kind> <from>` to stdout, one per line, flush immediately).
2. **Wake side-channel (one transport, MVP): file-watcher**
   - Optional `--watch <dir>`: stdlib polling at 1s on a wake directory (G1 decision Q1: zero
     new dependencies). Convention: producers MAY drop `<event-id>.wake` sentinel files;
     station treats a sentinel only as a hint to poll **now** — never as the event itself
     (contents are never read).
   - No sentinel → the `--interval` poll still guarantees delivery (wake = cache).
3. **Cursor**: `registry/station/<seat>/cursor.json` (last processed event id) — runtime state,
   not repo content. Crash-safe: write-after-ack only (atomic tmp + replace;
   the cursor never runs ahead of flushed output; a re-run replays nothing already acked).
4. **Idempotent wake lines**: same event never printed twice per cursor epoch; re-run after crash
   replays nothing already acked.
5. **Waybill deadline check (escalation hook, minimal)**: if an unclaimed `to:` post carries a
   `deadline` field that is now past, station emits `ESCALATE <event-id> <deadline>` line. No
   auto-posting to other seats in MVP (the human/seat decides) — that is WAKEGRID-002.

### 2.1 Conventions this slice fixes (code-level)

- A **post** is any event whose `payload["to"]` names a seat (queue = projection, architecture §5).
- A post is **claimed** iff some `claim`-kind event lists its id in `refs`.
- **ESCALATE** is a standing re-check each sweep over *all* of the seat's posts (a deadline can
  pass long after first sight); escalated ids persist in the cursor file → fires exactly once
  per post, across restarts.

## 3. Non-goals (deferred)

- Auto-posting escalation events to escalation chains (WAKEGRID-002)
- Webhook/SSE/Matrix transports; cross-network wake (v0.3)
- systemd unit generation (an ops runbook documents a manual unit)
- Multi-seat single process (one station per seat, `--once` composes with cron if needed)

## 4. Open questions (G1 to decide)

- **Q1**: `watchdog` dependency vs stdlib polling for `--watch`. Recommendation: stdlib polling
  (zero new deps, 1s latency acceptable at our scale; swap later if P0 loops demand).
  **→ decided for MVP: stdlib polling (`holon/station/watcher.py`).**
- **Q2**: wake-line output contract — stdout lines vs a local unix socket. Recommendation: stdout
  lines for MVP (composable: `holon station run | while read ...`).
  **→ decided for MVP: stdout lines, flushed immediately.**

## 5. Acceptance checklist (spec-embedded)

- [x] pytest: station polls a temp fabric, prints one WAKE line per new `to:`-addressed event, in
      causal order; non-addressed events produce nothing — `test_wake_lines_causal_order_non_addressed_silent`
- [x] pytest: cursor idempotency — restart with same cursor replays zero lines; new event after
      restart prints exactly once — `test_cursor_idempotency_restart_replays_nothing`
- [x] pytest: `--once` mode exits 0 after one sweep (cron-composable) — `test_once_mode_cli_exits_0_after_one_sweep`
- [x] pytest: sentinel-file hint triggers immediate poll even mid-interval; **deleting all
      sentinels changes nothing** (poll still delivers) — cache-loss safety test —
      `test_sentinel_hint_beats_interval_cache_loss_still_delivers` (+ watcher semantics unit test)
- [x] pytest: past-deadline unclaimed post emits ESCALATE line once; claimed post does not —
      `test_escalate_past_deadline_unclaimed_once`
- [x] CLI smoke: two terminals — producer posts event, station with
      `--watch` wakes <2s; without `--watch`, wakes ≤interval
- [x] `docs/specs/WAKEGRID-001.md` merged; README wake-grid row updated — this file + README Status
- [x] ops note — manual systemd unit example + log hygiene

## 6. Gates & rollback

- G1 review → fix → G2 (seat_d batch review, 10-11 evening) → merge.
- Rollback: pure addition (new module + CLI subcommand + registry runtime dir); revert removes all.
