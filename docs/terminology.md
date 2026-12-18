# Holon Terminology — three layers, one system

> Naming provenance: the project name was adjudicated by a four-seat blind review (2026-10-05, 3/3).
> The Consist proposal contributed the railway lexicon and the six pillars; the Holon proposal
> contributed the holonic ontology. Both preserved — layered.

## Layer 1 — Ontology (theory & schema identifiers)

| Term | Meaning |
|---|---|
| `holon` | an autonomous-whole-that-cooperates: any agent in the org (after Koestler 1967) |
| `holarchy` | the org itself: holons nesting holons (seat → sub-agent → ACP-driven worker) |
| `self-assertive` / `integrative` | the two tendencies of every holon (autonomy vs. cooperation) — used in agent-card capability descriptions |
| `parent_holon` / `holons[]` | agent-card nesting fields — the schema-level home of holarchy |

## Layer 2 — Mechanism (API & code identifiers; industry-standard words)

| Term | Meaning |
|---|---|
| `adapter` | per-harness coupler implementation (API / CLI / mailbox / human) |
| `registry` | agent-card store |
| `scheduler` | pluggable dispatch policy (centralized / self-organizing / hybrid) |
| `probe` | liveness/health check |
| `receipt` | **receipt (登记回执) = five-tuple (action / target / time / result / evidence) + audit-chain role** — an audit unit, not merely an ack; may exist independently of any task (waybill semantics). Payload per `docs/specs/SUBSTRATE-001.md` |
| `queue` | task backlog (a projection of addressed-but-unpicked posts — see `docs/architecture.md` §5) |

## Layer 3 — Narrative (docs, talks, README flavor)

The railway analogy — **a consist is a train's full formation: heterogeneous locomotives, standard couplers, one brake line, one cab.** Railway ops spent a century governing heterogeneous mobile units; we borrow the vocabulary for storytelling (and this doc) but keep it **out of API identifiers** (no translation tax on contributors who already know `adapter`).

| Railway | Holon component |
|---|---|
| consist 编组 | the whole agent org |
| station 车站 | per-host daemon |
| coupler 车钩 | adapter (API/CLI/mailbox/human) |
| yard 编组场 | task board |
| waybill 运单 | receipt / action registration |
| train order 行车令 | urgent trigger order |
| dispatcher 行车调度员 | scheduler role (pluggable) |
| block 闭塞 | resource exclusivity (single-writer lease — one stream, one writer; cross-stream direct writes forbidden) |
| cab signal 驾驶室信号 | task state display (A2A vocabulary) |
| track circuit 轨道电路 | liveness detection |

**Slogan (narrative layer, permanent):** *heterogeneous engines, one train.*
