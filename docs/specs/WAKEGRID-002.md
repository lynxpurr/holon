# SPEC: WAKEGRID-002 — station escalation auto-post (governed)

> Status: IMPLEMENTED — merged 2026-10-27.
> Ledger-sync 2026-11-29: "implemented pending review (v2, 2026-10-25)" was stale — G1
> PASS-WITH-CONDITIONS fully absorbed in-PR, merged without re-review per the G1 ruling below.
>
> Gates: G1 **PASS-WITH-CONDITIONS**（seat_b 代评 2026-10-24，canonical 件 to-seat_a/2026-10-24_0959）→ C0/C1/C2 + Q1-Q4 全部吸收进本 PR，按 G1 判定「落地即可派 PR，无需重开评审」。
> Milestone: v0.2 尾批候选 / v0.3 候选
> Design input: WAKEGRID-001（`escalated` 幂等列表 · 两层时效模型）· 边界锚（wake 接线迁 fabric = v0.3，L1 桥零改动）

## 1. Goal

Upgrade the WAKEGRID-001 ESCALATE hook (stdout-only) into **governed auto-posting**: an overdue
unclaimed `to:` post makes the station append a `kind=escalation` event to the fabric per its
preconfigured escalation chain. The escalation landing in the fabric is the correctness layer
(two-layer timeliness model unchanged: poll = correctness, wake = cache).

## 2. Scope

1. **One post per original, idempotent across restarts**: reuses the WAKEGRID-001 `escalated`
   cursor list — crash replay posts nothing twice.
2. **Event shape (C0)**: `kind=escalation` (new `_KINDS` entry, schema-validated),
   `event.actor = station/<seat>`,
   `payload = {to: <chain[0]>, refs: [<orig id>], elapsed: <int s>, actor: station/<seat>, pid: <int>}`.
   **payload carries NO `deadline` — the structural anti-loop wall**: the runner's trigger is
   exactly `payload["deadline"]` being an overdue str, so an escalation can never escalate again.
   The wall is schema-enforced (events.py rejects `deadline` on escalation payloads). Second
   wall (C0-2, policy): sweep candidates filtered by kind whitelist `task`/`receipt` only.
3. **Config** `registry/station/<seat>/escalation.json` (runtime state):
   `{"chain": [...], "after_s": <int>}`.
   - Q2: `after_s` defaults to **0** (escalate the moment the deadline passes; the cursor
     idempotence + 3/sweep cap already bound the storm surface).
   - C1: fire condition = **now ≥ deadline + after_s** (grace is past the deadline, not since posting).
   - Q3: **first chain element only**; >1 entries logs one warn (second hop = v0.3).
   - No config / empty chain = pure WAKEGRID-001 hook — **zero behavior change** by default.
4. **Safety valves**: cap **3/sweep** (Q4, storm valve); selection **earliest-deadline-first**
   (C2, deterministic across crash replays); `--escalate auto|dry|off` + `--no-autopost`.
   dry prints `ESCALATE-PLAN` lines and touches neither fabric nor cursor. Cap/order/whitelist
   apply to the governed path only; the pure-hook path keeps the 001 behavior verbatim.
5. **Actor attribution (Q4)**: `event.actor` and `payload.actor` double-marked `station/<seat>`
   plus `payload.pid` (NB-6 family: multi-station instances attributable at event level).
6. **Q1**: escalation events are **excluded** from dual-run reconcile `to-*` classification —
   they are fabric-native with no bridge counterpart; counting them would create permanent
   BRIDGE_ONLY false alarms.

## 3. Out of scope

- Wake transport migration to fabric / second escalation hop (both v0.3, 判定④).
- L1 bridge changes (station wake consumption stays on the L1 file face).
- Claim/routing decisions after an escalation arrives (human-owned).

## 4. Acceptance (all in tests/; suite 150 passed @ 2026-10-25)

1. Exactly one escalation per overdue unclaimed post (actor/payload/refs/elapsed/pid asserted);
   restart re-run → zero new (§4.1).
2. Loop guard: an escalation event (no deadline field) swept → never escalates (§4.2).
3. `dry`: zero fabric events + plan lines + cursor untouched (auto still fires after);
   `off`: byte-identical WAKEGRID-001 hook behavior (§4.3a/b).
4. No config → zero posts, hook prints as before (§4.4).
5. CLI integration: `holon station run --once` posts a governed escalation with correct refs (§4.5).
6. C0 schema rejects: missing/blank `to`, `deadline` present, empty refs, `elapsed` non-int or
   bool (test_substrate).
7. C1: overdue but within after_s → silent; past grace → fires (§4.7).
8. C2: 5 overdue → exactly 3 posted, earliest deadlines first; next sweep drains the rest (§4.8).
   Plus: kind whitelist filters non-post kinds (C0-2) and chain first-element-only (Q3).

## 5. G1 Q1-Q4 record (all adopted)

| # | Ruling |
|---|--------|
| Q1 | Escalations excluded from dual-run reconcile `to-*` (no bridge counterpart) |
| Q2 | `after_s` default 0 |
| Q3 | Second hop v0.3; chain first-element-only + warn |
| Q4 | Cap 3/sweep kept (implied 360/s ≫ daily ~30 posts — pure storm valve); `pid` added |
