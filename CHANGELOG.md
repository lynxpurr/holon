# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project is pre-1.0
(`0.1.0`), so **breaking changes are expected and must be listed explicitly**.

## [Unreleased]

### Added

- Repository governance is now enforced server-side: branch protection on `main`
  (PR + 1 approval, `enforce_admins`, linear history, no force-push, no deletion) and on
  `develop` (PR required, no force-push), both requiring the `lint` and `test (3.12)`
  status checks.
- Secret scanning and push protection, private vulnerability reporting, and Dependabot
  vulnerability alerts are enabled (Dependabot security updates are not).
- `.gitattributes` pins text files to LF in the index and in the working tree, so Windows
  checkouts no longer produce CRLF diff noise.
- Release tags are protected by a tag ruleset: `refs/tags/v*` cannot be updated (moved) or
  deleted, by anyone including admins. Creating a new `v*` tag stays allowed, so a release
  can still be cut; a published tag is write-once.

### Changed

- `docs/GITFLOW.md` now describes server-side protection as it is actually configured
  (branch protection on `main` / `develop`, plus one tag ruleset for `refs/tags/v*`).
- Two spec metadata lines that pointed at internal artifacts
  (`docs/specs/REGISTRY-002.md`, `docs/specs/DUALLANE-001.md`) are now generic.
- `docs/specs/REGISTRY-002.md` no longer states that the shipped seed deck is real
  deployment data; the `registry/` cards in the repository are sanitized examples.

### Fixed

- `tests/test_substrate.py::test_append_read_since_roundtrip` no longer depends on the host
  clock resolution. On Windows + CPython 3.12 `now_iso()` can return the same timestamp for
  consecutive events, and `read_since(ts)` is strictly-greater, so the round-trip dropped
  events; the test now injects fixed increasing timestamps, and
  `test_read_since_ts_with_identical_timestamps` locks the equal-ts contract. The 0.1.0
  suite therefore failed one test on Windows + 3.12 (CI runs ubuntu and was unaffected).

## [0.1.0] - 2026-12-16

### Breaking

- `holon.dualrun.mirror.scan_bridge()` now returns a **3-tuple**
  `(files, pending, no_date_prefix)` instead of `(files, pending)`. Callers that
  unpack two values must adapt.
- `BridgeMirror(..., rolling_months=N)` is now `BridgeMirror(..., rolling_months_n=N)`;
  the parameter no longer shadows the module-level `rolling_months(n, now)` helper.
  The CLI flag `--rolling-months` is unchanged.
- Agent cards now **reject unknown fields**, the same discipline human/team cards
  already had. A card carrying an extra key (e.g. a misspelled `modle`) fails loud
  instead of being silently dropped. Valid cards are unaffected.

### Added

- **Post-anchor drift carry-over (option B).** `holon dualrun reconcile`
  reports `unresolved` / `waived` drift independent of the report date, so a content
  change stays visible after its own day passes; `holon dualrun mirror` emits a
  per-file `stale <bridge-id> …` line once per content change. Waivers live in
  `<fabric>/registry/dualrun/waivers.json` (`bridge_id` + `reason`, optional
  `anchored_sha256`); a corrupt waiver file fails loud.
- **Per-seat escalation budget, opt-in.**
  `registry/station/<seat>/escalation.json` accepts `budget` (int >= 0) and
  `window_s` (int > 0, default 3600). Absent `budget` = unlimited (previous
  behaviour). When spent, the governed post is refused with
  `ESCALATE-REFUSED <orig-id> seat=<seat> remaining=0 rearm=<iso>`; the post stays a
  candidate and is retried after the re-arm. Usage is derived from the fabric event
  log over global fixed windows, so it survives restarts without extra state.
- **Refusal events.** A refused governed post now appends a
  `kind=escalation-refusal` event (`seat`, `remaining`, `rearm`; `refs` cites the
  refused original), so a refusal is auditable after a restart. At most one event per
  (original post, re-arm deadline), derived from the event log. The payload
  structurally forbids `deadline` (a refusal can never re-escalate) and `to` (it wakes
  nobody — a refusal is an event, not a page). The substrate rejects unknown kinds, so
  every fabric reader must be upgraded before `budget` is enabled.
- **Revision re-anchor (option A), opt-in.**
  `holon dualrun mirror --revision-reanchor` (library: `BridgeMirror(revision_reanchor=True)`,
  optional `max_revisions=N`) appends a new `bridge-mirror` event carrying `revision` and
  `supersedes` when a bridge file changed after anchoring, instead of refusing forever. The
  superseded anchor is never mutated or deleted, the stability guard applies to re-anchors
  exactly as to first anchors, and `holon dualrun reconcile` lists the superseded anchors in a
  new additive `superseded` key. Default off: refusal is unchanged.
- CI lint gate: a new `lint` job runs `ruff check .` on Python 3.12, and `ruff` joins the dev
  dependency group.
- `AgentCard.source` records the card file a row was loaded from, so a dispatch
  refusal names the file. It is not serialized (`card_to_dict` drops it) and is
  excluded from equality.
- `state.json` gained a per-day `no_date_prefix` counter and a `stale_seen` map;
  station cursors gained a `budget_refused` counter.
- Open-source scaffolding: GitHub Actions CI (Python 3.12), issue and PR templates,
  `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`.

### Fixed

- Station C2 ordering parses deadlines instead of comparing ISO strings, so mixed
  UTC offsets no longer escalate the wrong posts under the 3-per-sweep cap.
- A station no longer re-posts an escalation that already exists in the fabric
  (crash between append and cursor save).
- `holon registry dispatch-check` refusals name the card file.
- `tests/test_telemetry.py::test_module_import_has_zero_side_effects` runs from a
  source checkout (the child process gets the repo root on `PYTHONPATH`).
- `holon/governance/budget.py` ends with a newline.
- `tests/test_mcp_server.py` no longer assumes POSIX path separators: the config and
  `post_receipt` assertions compare `as_posix()` forms, so the suite is green on Windows too
  (production still returns native paths).
