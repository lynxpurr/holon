# REGISTRY-002 — `Human` / `Team` cards (governance-as-code)

> Status: adopted (v0.2). Origin: dispatcher spec DRAFT v1 (2026-10-10),
> design input: 早期内部架构评审（未公开）.
> Dogfood: the seed deck is a real four-seat org (four seats + principal) —
> real data, not a demo.

## 1. Goal

Make the governance charter machine-readable: `Human` and `Team` as registry
card types, alongside existing agent cards. Effect: charter state (who holds
which authority tier, how teams vote) becomes registry data — revisions ride
the fabric's normal single-writer discipline and are auditable as commits.
This is the machine version of "charter 固化" (prose → data).

## 2. Scope

1. **Two new card types** in the registry schema (extend alongside existing
   agent cards; existing agent-card shape untouched):
   - `human`: `id`, `display_name`, `authority_tier` (string, e.g. `"L0"`), `notes?`
   - `team`: `id`, `display_name`, `members` (list of card refs: agent/human),
     `voting` object: `quorum` (e.g. `"3/4"`, format `n/m`, `1 <= n <= m`),
     `veto_window_hours?` (positive int), `notes?`
2. **Seed deck** (real org data, dogfood): one `human` card (principal, L0) +
   one `team` card (the four-seat cabinet, quorum `3/4`, veto 48h).
3. **CLI**: `holon registry list` / `holon registry get <id>` cover the new
   types; `holon registry validate` checks schema (unknown fields rejected;
   members must resolve to existing cards) plus deck coherence (unique ids).
4. **Loader/governance note**: cards follow the same single-writer discipline
   as the rest of the registry (no new write path). A charter revision =
   card edit = one fabric commit.

## 3. Non-goals (deferred)

- Enforcement: nothing *executes* authority tiers or voting rules yet
  (evaluator integration is a later governance batch; this spec only makes
  the state expressible).
- History/versioning inside cards (git history is the versioning).
- Multi-team hierarchy (one flat team level is enough for the live org;
  `validate_deck` rejects team → team member refs).

## 4. Resolved questions (G1)

- **Q1 — member refs by card id vs seat address**: **card id** (stable),
  resolved against the loaded deck (agent `name` / human `id`). Seat-address
  annotation is not encoded in v0.2; cards stay addressing-agnostic.
- **Q2 — seed deck in-repo vs runtime-only**: **in-repo
  `registry/seed/`** — the charter IS content, auditable by design. The
  loader reads it in place; there is no copy/deploy step and no second write
  path.

## 5. Implementation notes

- Layout: agents in `registry/<seat>.json` (unchanged, REGISTRY-001);
  governance cards in `registry/seed/<id>.json`, each declaring
  `"type": "human" | "team"`. `load_cards()` still returns agent cards only
  (existing consumers unaffected); `load_seed_deck()` loads the deck;
  `load_deck()` = agents + seeds, schema-validated per file and
  deck-coherent (unique keys, member refs resolve, no team nesting).
- Serialization (`card_to_dict`): agent cards keep their historical shape;
  human/team cards carry a leading `"type"` discriminator and omit
  `None`-valued optional fields (minimal payloads round-trip byte-equal).
- The in-repo dogfood deck needs the four seats' agent cards present so team
  member refs resolve in a fresh clone: the roster ships as
  `registry/{seat_a,seat_b,seat_c,seat_d}.json`, minimal example cards.
- MCP surface: `registry_list` / `card_get` now serve the full deck; the
  `card_get` parameter stays `seat` for API stability, `status` reports
  `card_key` for every card kind.

## 6. Acceptance checklist

- [x] pytest: schema round-trip — valid human/team cards parse+serialize;
      invalid (missing quorum, dangling member ref, unknown field) rejected
      with clear errors
- [x] pytest: seed deck validates; CLI `registry list` shows both new types;
      `registry get <id>` round-trips
- [x] pytest: existing agent cards unaffected (regression)
- [x] dry-run smoke (worktree): full registry load with seeds, zero warnings
- [x] `docs/specs/REGISTRY-002.md` merged; README registry section mentions
      Human/Team

## 7. Gates & rollback

- G1 → fix → G2 (seat_d batch, 10-11 evening). Rollback: additive schema +
  seeds; revert removes.
