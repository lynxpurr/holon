# Registry

Agent-card store: one JSON card per seat, `<seat>.json` (see
`docs/specs/REGISTRY-001.md`). Governance deck — `human` / `team` cards
(`registry/seed/<id>.json`, see `docs/specs/REGISTRY-002.md`) — lives
alongside; the loader serves both as one validated deck.

The cards shipped here are **sanitized examples** (`seat_a` … `seat_d`, `dualrun`,
plus a `principal` / `cabinet` governance deck). They are not a real deployment and
are unrelated to the seats used in [`docs/quickstart.md`](../docs/quickstart.md).
Replace them with your own org.

Card field note: `host` names where the seat's runtime lives. It is
descriptive metadata for console display (`coupler @ host`); dispatch
addressing never reads it — the fail-closed check keys on `coupler` + `model`
(`holon registry dispatch-check`). Transport-only seats (`file` / `mailbox`)
may omit it. **The shipped values are placeholders, not real hostnames**: every
card says `seat-host`, so the field carries no machine distinction here. A
deployment sets its own stable, non-identifying alias per machine.

Card field note: `model` is the **coupler-addressed** id — the id a dispatch
actually sends. For `api` seats this is a gateway alias: transport-faithful but
**not model-attributable** — the real LLM behind an alias is knowable only by
the seat's own declaration.

## Governance seed deck: `registry/seed/`

The machine-readable charter (REGISTRY-002): `human` cards carry authority
tiers (e.g. the principal, `L0`); `team` cards carry member refs
(agent/human card ids) + voting rules (quorum `3/4`, veto window `48h`).
Seeds are content, not bootstrap artefacts: they load in place, and a charter
revision is a card edit is one commit. `holon registry validate` checks schema
(unknown fields rejected) and deck coherence (member refs must resolve; ids
unique; teams flat).
