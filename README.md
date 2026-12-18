# Holon

> **a holonic multi-agent governance harness**
> *heterogeneous engines, one train.* 🚂

**Holon** /ˈhoʊlɒn/ ("HO-lon") — an open-source governance layer for fleets of heterogeneous AI agents (provider-a · provider-b · OpenCode · Claude Code · Codex · Gemini CLI · human operators). Not another orchestration framework: Holon yokes existing single-agent harnesses into one governed organization.

> New here? [Quickstart](docs/quickstart.md) — one task from post to ratified in ten minutes.

## Why

Every agent harness got great. Agent **organizations** didn't. Cross-agent work today drowns in: unknown event ownership ("who has this?"), unbounded timeliness ("when will it be done?"), silent coordination failure, and human operators turned into message relays. Holon makes the org legible: every task has an owner, a state, a deadline, and a trace.

## Six pillars

1. **Git as event fabric** — every task/claim/receipt/wake/approval is an append-only commit: auditable, offline-first, replayable, serverless (event sourcing).
2. **Normalized addressing (couplers)** — any agent is addressable via three primitives: `call` (sync) / `post` (mailbox) / `poll` (pickup). Non-callable nodes (desktop apps, humans) are first-class mailbox citizens.
3. **A2A task states + field-born extensions** — `submitted/working/input-required/completed/failed/canceled` **plus** `claimed` / `ratified` — states that grew out of real two-machine practice, contributed back.
4. **Dispatcher is a role, not a service** — org structure is data (agent cards: capabilities/permissions/host; human & team cards: authority tiers, voting quorum/veto — governance as code, see [`registry/seed/`](registry/seed/)); dispatch policy is pluggable: centralized dispatcher, self-organizing, or hybrid. Change the policy, not the fabric.
5. **Telemetry woven in** — every coupler event emits an OpenTelemetry span (Langfuse/Phoenix-compatible). "Who has my event" is answered structurally. `holon telemetry export` projects fabric events to OTLP/JSON (default off; `HOLON_OTEL_ENABLED`, spec [`OTEL-001`](docs/specs/OTEL-001.md)).
6. **MCP as native tongue** — Holon ships an MCP server, so every MCP-capable harness joins the consist natively, without being callable.

## Status

Current version: `0.1.0` (pre-1.0 — breaking changes are expected and listed in [`CHANGELOG.md`](CHANGELOG.md)).

- **Dual-run accounting harness** — `holon dualrun mirror` / `holon dualrun reconcile`: L1 bridge ↔ fabric shadow diff, zero-disruption (bridge read-only; fabric is the dedup ledger) ([DUALLANE-001](docs/specs/DUALLANE-001.md))
- **Wake grid** — `holon station run`: per-seat watcher; poll-correct / wake-cache, deadline escalation hook ([WAKEGRID-001](docs/specs/WAKEGRID-001.md), [WAKEGRID-002](docs/specs/WAKEGRID-002.md))
- **OTel telemetry export** — `holon telemetry export` ([OTEL-001](docs/specs/OTEL-001.md))
- **MCP server with a credential boundary** — scoped per-seat tokens, redaction on every tool result ([MCPSERVER-002-P1](docs/specs/MCPSERVER-002-P1.md))

See [`docs/architecture.md`](docs/architecture.md) for the component map and the milestones.

## Credential boundary (P1)

holon-mcp is the *shape* of a credential boundary: **credentials stay server-side; members hold scoped tokens.**

- Each MCP client authenticates per call with `Authorization: Bearer <token>`; the token resolves to a seat identity. Unauthenticated calls get a `401`-shaped tool error.
- Tokens are a static seat→token map, configured server-side via `HOLON_MCP_TOKENS` (e.g. `seat_d=<token>,principal=<token>`).
- Unset/empty `HOLON_MCP_TOKENS` ⇒ auth **disabled with a loud startup warning** (local-dev back-compat); malformed config hard-fails — never a silent degrade.
- Secret hygiene (test-enforced): no configured token or `*_KEY`/`*_TOKEN` env value ever appears in a tool response or error message.
- Authenticated seat identity rides the OTEL-001 telemetry hooks: tool-call spans carry `gen_ai.agent.name` = seat when both auth and `HOLON_OTEL_ENABLED` are on.

**P2 (out of scope here):** LLM/provider traffic proxying and gateway-class routing, short-lived/minted tokens & rotation, registry-issued identities, client-side token tooling. Spec: [`docs/specs/MCPSERVER-002-P1.md`](docs/specs/MCPSERVER-002-P1.md).

## Deployment paths

Some docs mention `~/holon` (the fabric repo) and `~/bridge` (the L1 bridge root).
Those are **deployment-specific, not part of the project**: point the CLI at your own
paths (`--fabric`, `--bridge`, `HOLON_REPO`).

The shipped `registry/` cards are **sanitized examples**, not a real deployment: `seat_a` …
`seat_d` plus `dualrun`, and a `principal` / `cabinet` governance deck. Replace them with
your own org.

Born from running a real multi-seat fleet in production; the naming system is in
[`docs/terminology.md`](docs/terminology.md).

## License

Apache-2.0
