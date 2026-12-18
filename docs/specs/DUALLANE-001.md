# SPEC: DUALLANE-001 — dual-run accounting harness (L1 bridge ↔ fabric diff)

> Status: IMPLEMENTED — merged 2026-10-10.
> Merged via the batch pipeline (independent verification → PR → batch merge).
> Milestone: dogfood 前置件 · design input: docs/architecture.md §6（吸收现役 fleet，零中断）
> Purpose: 证明 fabric 与 L1 桥可以双轨跑同一段真实协调流量且**零差异**，给切换判定提供机械证据。

## 1. Goal

A small CLI that watches BOTH lanes for a traffic class and produces a daily reconciliation
report: every delivery on the bridge (file created in `to-<seat>/`) gets mirrored as a fabric
post event (same id, same payload hash), and every mirrored pair is verified
(content-hash equal, ordering compatible, no orphans on either side at EOD).

## 2. Scope (MVP)

1. **Mirror daemon-lite** (`holon/dualrun/mirror.py`, library + CLI `holon dualrun mirror`):
   - Input: `--bridge <dir>` (L1 root containing `to-<seat>/`), `--fabric <repo>`.
   - On each new bridge file (poll, station watcher primitives): emit a fabric post event
     with `kind="bridge-mirror"`, `to=<seat>`, payload-by-reference (path + sha256), plus the
     bridge file id in the envelope `cause` field (traceability line bridge→fabric).
   - Idempotent: bridge file sha → event dedup; re-run mirrors nothing.
2. **Reconcile** (`holon dualrun reconcile`):
   - Reads a day window: bridge files vs fabric mirror events; emits per-class counts + any
     mismatches: `BRIDGE_ONLY` (missed mirror), `FABRIC_ONLY` (phantom event), `HASH_MISMATCH`.
   - Output: human table + machine JSON (`registry/dualrun/report-YYYY-MM-DD.json`, runtime state).
3. **Traffic-class filter**: `--pattern` glob (e.g. `to-seat_c/20*` for a single seat first —
   the dogfood first class is P1/P2 receipts).
4. **Zero-disruption guarantee**: mirror is read-only w.r.t. the bridge; it never writes bridge
   files, never mutates existing fabric events; consumers of the bridge are untouched.

## 3. Non-goals (deferred)

- Reverse mirroring (fabric→bridge), cutover switch itself, auto-remediation of mismatches
- Real-time wake on bridge (poll is enough for reconciliation purposes)
- Multi-class simultaneous rollout (one class at a time, per the cutover discipline)

## 4. Decisions (resolved in implementation)

- **Q1 — mirror event `from` seat identity: dedicated utility seat card.** All mirror writes
  carry `actor="dualrun"`; the card (`registry/dualrun.json`, coupler `file` — a new read-only
  tooling coupler) exists so its writes never impersonate a real seat. Station wake lines for
  the target seat therefore show `bridge-mirror dualrun`, never a forged sender.
- **Q2 — EOD snapshot vs rolling: rolling counts + EOD report.** Mirror bumps per-day rolling
  counters in `registry/dualrun/state.json` each sweep (Q2 recommendation); reconcile emits the
  EOD artifact `registry/dualrun/report-YYYY-MM-DD.json`. Both are runtime state, never events.
- **Envelope `cause`:** the implemented v0.1 envelope has no dedicated cause field, so the
  bridge file id rides in `meta.cause` (envelope-level, outside the payload); `payload.path`
  carries the same bridge id (= bridge-relative posix path, unique under the L1 naming
  convention).
- **Dedup ledger:** the fabric itself — a bridge file is keyed by `(bridge_id, sha256)`;
  re-run is a no-op without any local cursor. A `bridge_id` whose sha changed (mid-write
  caught, tamper) is skipped as STALE with a warning, never silently re-mirrored — the
  mismatch surfaces in reconcile instead.
- **Mid-write guard:** files modified within `--settle` seconds (default 2) are deferred to the
  next sweep ("pending"), not mirrored half-written.

## 5. Acceptance checklist (dispatcher-verified)

- [x] pytest: bridge fixture dir → mirror → fabric has one event per file, payload ref hash
      matches, `cause` carries bridge id; re-run mirrors zero
      (`test_mirror_one_event_per_file_payload_and_cause`, `test_mirror_rerun_mirrors_nothing`)
- [x] pytest: reconcile on clean mirror = zero mismatches; injected cases (delete bridge file,
      tamper event, extra event) each produce the right mismatch class
      (`test_reconcile_clean_mirror_zero_mismatches`, `test_reconcile_injected_mismatch_classes`,
      `test_reconcile_deleted_bridge_file_is_fabric_only`)
- [x] pytest: bridge dir is byte-identical before/after mirror runs (read-only proof)
      (`test_bridge_dir_byte_identical_after_mirror` — bytes, modes AND mtimes)
- [x] CLI smoke (worktree): mirror a real captured sample of the live bridge root read-only
      copy; reconcile report generated (dogfood class `to-seat_c/2026-*`)
- [x] `docs/specs/DUALLANE-001.md` merged; README dualrun row (this file + README Status)

## 6. Gates & rollback

- G1 → fix → G2 (seat_d batch). Rollback: additive module + CLI; remove = revert.
