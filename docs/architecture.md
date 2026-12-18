# Holon Architecture (v0.1)

## 1. Positioning

Holon is a **governance layer above single-agent harnesses**. It does not replace provider-a / provider-b / coding CLIs; it yokes them into one auditable organization: registry, addressing, task fabric, policy, telemetry.

Theoretical frame: Koestler's holon (1967) — an agent is simultaneously an autonomous whole and a cooperating part. Organizations are **holarchies**: seats nest (provider-a spawns sub-agents, drives OpenCode via ACP — holon within holon). This nesting is Holon's structural differentiator vs. flat multi-agent orchestrators.

## 2. Six pillars

(as in README; the pillars were drafted 2026-10-05 and preserved in full after the naming adjudication — see `docs/terminology.md` for provenance.)

1. Git event fabric (append-only, event-sourced, serverless)
2. Coupler normalization (`call`/`post`/`poll`)
3. A2A states + `claimed`/`ratified`
4. Dispatcher as role (policy pluggable: centralized / self-organizing / hybrid)
5. OTel telemetry woven in
6. MCP native tongue

## 3. Components (monorepo)

| Package | Duty | v0.1 scope |
|---|---|---|
| `holon-core` | agent registry (agent cards), coupler interface, addressing | card schema + adapter ABC |
| `substrate` | event fabric: artefact store over git; file semantics (Syncthing-compatible) | commit schema, inbox protocol |
| `governance` | policy engine: priority classes (P0–P3), tiers (Tier 0/1/2), SLA escalation, quorum | policy YAML schema + evaluator stub |
| `telemetry` | OTel spans per event; export to Langfuse/Phoenix | span schema |
| `station` | per-seat watcher: wake lines, poll fallback, deadline escalation hook | `holon station run` / `holon station status` (read-only summary) (WAKEGRID-001, WAKEGRID-002) |
| `console` | `holon status` — one command to see the whole org; dashboards later | CLI skeleton |

## 4. Three-layer lexicon

- **Ontology layer** (theory/schema): `holon`, `holarchy`, `self-assertive` vs `integrative`, `parent_holon`/`holons[]` agent-card fields
- **Mechanism layer** (API/code identifiers): industry-standard words — `adapter`, `scheduler`, `registry`, `probe`, `receipt`, `queue`
- **Narrative layer** (docs/talks): the railway nine-piece analogy + slogan — see `docs/terminology.md`

## 5. Coupler taxonomy

| Coupler type | Primitives | Examples |
|---|---|---|
| API | call | provider-a gateway, provider-b REST |
| CLI | call/poll | OpenCode, Codex, Gemini CLI, Claude Code (ACP or `-p`) |
| Mailbox | post/poll | seat_d (desktop, not callable), human bridge |
| Human | post (via feishu/telegram) | principal — P0 immediate / P1 digest / P2 archive |

**Fabric semantics of `post`/`poll`.** Adapters are defined against the
fabric's single-writer invariant: each event stream has exactly one writer (its owner holon's
adapter); cross-stream direct writes are forbidden. Concretely:

- `post` → the poster writes a `post.created` event **to its own stream** with a `to:` field
  naming the target queue; it never writes into the target's stream.
- `poll` → the picker writes a `poll.picked` event **to its own stream**, referencing the
  post event ids to establish causality.
- The **queue is a projection** — the set of `to:`-addressed posts not yet picked — computed
  from events, never hand-edited.

This is why the task board cannot conflict: shared views are projections, and the single-writer
discipline makes `block` (single-writer lease) a structural guarantee rather than a convention.
Full specification: `docs/specs/SUBSTRATE-001.md` (event envelope, single-writer
discipline, call/post/poll on the fabric).

## 6. Adoption path

The first real workload is an existing multi-seat org: absorb its current bridge inbox
protocol, dispatcher metrics and digest/follow-up jobs into substrate + telemetry.
No green-field demos until a live org runs on Holon.

Milestones:
- **v0.1 (self-hosted replacement)** — fabric + agent cards + API/mailbox couplers + yard + waybill + `holon status`
- **v0.2** — MCP server + OTel export + wake-grid policies
- **v0.3 (federation)** — consists link across networks (A2A/AGNTCY interop)

## 7. Tech choices

- Python 3.12 pinned (no 3.13 free-threading adventure yet)
- **Implementation language is not locked for members:** Python 3.12 pins the
  Holon core only. Adapters are independent processes that speak the fabric (files/git), so
  Python is never a runtime dependency for member agents or harnesses.
- `typer` CLI; single-file `station` daemon to start
- Event schema designed from day one for portability to Restate/Temporal-class runtimes
- Apache-2.0

## 8. Open design questions

1. **Git fabric vs. live RPC**: is append-only commit flow too slow for P0 loops (5-min escalation SLA)? Mitigation hypothesis: fabric is the source of truth, wake side-channels are cache.
2. **Single-writer discipline vs. concurrency**: git gives us `block` (闭塞) semantics for free, but merge conflicts on hot artefacts (e.g., one yard file) may become the new contention point. Alternative: per-agent yard shards.
3. **`ratified` semantics**: after a human approves an action, which seat owns the audit trail — fabric commit or approval-gate export? Risk of dual-source-of-truth.
4. **MCP server as choke point**: pillar 6 makes Holon valuable but also a critical dependency for all mailbox members. Degradation path when the MCP server is down?
5. **Python 3.12 pin**: right call for 2026? Revisit by v0.2.

## 9. Concurrency notes

**Inbox / mailbox (substrate)**: the current model is **single-agent,
sequential delivery** per `to-<seat>/` mailbox. The `exists()` collision
check in `write_message` has a TOCTOU race window under concurrent writers.
Constraint: before multiple simultaneous writers attach to one mailbox,
switch to atomic naming — `O_EXCL` create or a prefix-lease scheme —
instead of check-then-write. (Recorded here and in
`holon/substrate/inbox.py` module docstring; not fixed in code for v0.1.1.)

**Seat-name validation (mcp_server)**: `_SEAT_RE` uses `re.fullmatch` (not a
`$`-anchored `search`/`match`), so a trailing newline can no longer slip
through and pollute the `to-<seat>\n/` namespace.
