# OTEL-001 — v0.2 slice A: event→span telemetry export

> Status: IMPLEMENTED (2026-10-10) — spec reviewed as DRAFT v1 (2026-10-09, seat_a); Q1–Q3 resolved below.
> Milestone: v0.2 first slice (architecture.md §6: OTel export; MCP server landed earlier).
> Dogfood mandate (architecture.md §"first workload"): serves absorbing dispatcher pilot metrics into
> substrate+telemetry — not green-field.

## 1. Goal

Turn substrate fabric events into OpenTelemetry spans and export them (OTLP), so the live fleet's
call→post→poll lifecycles become one auditable trace per logical task — powering the scheduler-seat_c
pilot metrics (Langfuse/Phoenix compatible via OTLP endpoint).

## 2. Scope (slice A)

1. **Span builder** (`holon/telemetry/spans.py`): pure function, event envelope → span record.
   - `trace_id` from envelope `trace` anchor (`meta["trace"]`, SUBSTRATE-001 §2); missing anchor
     → derive deterministically from causal chain root (no randomness — re-export of the same event
     always yields the same ids).
   - One span per event; span name = event kind; zero-duration at envelope ts.
   - Parent: cause ref (cross-stream link) if resolvable, else prev ref (same-stream chain).
2. **Exporter** (`holon/telemetry/exporter.py`): **hand-rolled OTLP/JSON batch writer** (Q1) —
   reads events since an event id / ISO ts, builds spans, writes export file / POSTs to endpoint.
   - Idempotent: watermark (exported event ids) + dedup; re-export same range = zero new records.
   - Offline-safe (fleet lesson): endpoint down → buffer to file, advance watermark
     (delivered-to-spool), non-fatal; buffered batches retry next run, never duplicated.
   - Exporter is a **read-only projection over fabric** — no new write path, single-writer
     discipline untouched. Fabric/schema untouched (pure addition).
3. **CLI**: `holon telemetry export [--since <id|ts>] [--dry-run] [--endpoint URL] [--repo PATH]`
   — batch mode first; no daemon in slice A.
4. **Toggles**: `HOLON_OTEL_ENABLED` (default **off**), `HOLON_OTEL_ENDPOINT`; `HOLON_REPO` for the
   fabric path (same convention as holon-mcp). Disabled ⇒ zero telemetry code paths execute;
   `--dry-run` (read-only counts) stays available. Import-time side-effect free (lazy env reads).
5. **Span schema table** in §5 below — single source for G1/G2 review.

## 3. Non-goals

- wake-grid policies (v0.2 slice B, separate spec)
- in-process auto-instrumentation of member harnesses (adapters stay independent processes)
- Phoenix-specific integration beyond OTLP compatibility
- live streaming daemon (batch mode validates schema + dogfood value first)

## 4. Decisions (resolved)

- **Q1 — hand-rolled OTLP/JSON vs `opentelemetry-sdk`**: **hand-rolled** (stdlib `urllib`/`json`
  only). Dep-light, matches "Python never a runtime dependency for members".
  `opentelemetry-proto` is a **dev extra** used solely as a conformance validator in tests
  (`ExportTraceServiceRequest` proto-JSON parse of real output).
- **Q2 — watermark storage**: **`registry/telemetry/`** under the fabric repo root (runtime state
  ≠ repo content): `watermark.json`, `buffer/` (offline spool), `exports/`
  (file mode).
- **Q3 — attribute naming**: aligned to **GenAI semantic conventions**
  (loongsuite/OTel-compatible): `gen_ai.agent.name` (seat) and `gen_ai.operation.name` (kind)
  are emitted alongside their `holon.*` equivalents; `holon.*` prefix reserved for
  genuinely Holon-specific fields (fabric sha, addressing, causality refs).

## 5. Span attribute table (normative)

| attribute | source | required | GenAI semconv equivalent |
|---|---|---|---|
| `holon.event.kind` | envelope kind | ✅ | `gen_ai.operation.name` |
| `holon.seat` | emitting seat (actor) | ✅ | `gen_ai.agent.name` |
| `holon.to` | `to:` address (payload/meta) | if present | — |
| `holon.fabric_sha` | commit sha appending the event | ✅ | — |
| `holon.cause` / `holon.prev` | causality refs (trace link/`meta.cause` / `refs[0]`) | if present | — |
| `holon.task_id` | task ref (payload/meta) | if present | — |
| `holon.event.id` | envelope id (audit join key) | ✅ | — |

Trace model: same causal chain ⇒ same `trace_id` (envelope anchor wins; else derived from chain
root). Resource: `service.name=holon`; scope: `holon.telemetry`.

## 6. Acceptance checklist

- [x] pytest: envelope→span mapping unit tests incl. trace propagation across a call chain
      (same trace_id, parent/child order) — `test_span_mapping_and_trace_propagation_across_chain`
- [x] pytest: idempotent re-export — same `--since` range twice ⇒ no duplicate spans
      (watermark+dedup) — `test_idempotent_reexport_same_range_zero_new_records`
- [x] pytest: `HOLON_OTEL_ENABLED` unset ⇒ exporter no-ops; module import has zero side effects —
      `test_disabled_toggle_exporter_noops`, `test_module_import_has_zero_side_effects`
- [x] dry-run: `holon telemetry export --dry-run --since <sha>` prints span/trace counts, writes
      nothing — `test_dry_run_prints_counts_writes_nothing`, `test_cli_dry_run_and_repo_flags`
- [x] real-run smoke: OTLP/JSON file output validates against OTLP schema (dev-extra
      `opentelemetry-proto` validator) — `test_export_file_validates_against_otlp_schema`
- [x] offline path: endpoint unreachable ⇒ buffered file created, exit 0, warning logged —
      `test_offline_endpoint_buffers_and_retries_next_run`
- [x] `docs/specs/OTEL-001.md` merged with §5 table (this file); README telemetry row updated

## 7. Gates & rollback

- G1 review conditions → fix → G2 (seat_d) as usual cycle; batch ≤ 1 pipeline run.
- Rollback: pure addition (new module + CLI subcommand); revert = remove both. No fabric/schema
  changes.
