# Holon branch discipline

- `main` = release branch (tags only; PR required; squash/rebase merge, linear history)
- `develop` = development integration branch
- `feature/<name>` = all new work → PR into `develop`

## Server-side protection

This repository is public, so GitHub branch protection is available and is the primary
enforcement for branches. One ruleset is configured, and it covers tags only:

- tags `v*`: update (moving a tag) and deletion are blocked for everyone, admins included;
  creation stays allowed, so a published release tag is write-once.
- `main`: require a PR + 1 approval, `enforce_admins`, linear history, no force-push, no deletion.
  Required status checks `lint` and `test (3.12)` must pass, and the head branch must be up to
  date with `main` before merging.
- `develop`: require a PR (admin bypass only for declared emergencies), no force-push.
  Required status checks `lint` and `test (3.12)` must pass.

The two status contexts are the job names in `.github/workflows/ci.yml`. Renaming a job makes
its context stop reporting, which blocks every PR until the protection rule is updated, so a
rename must land together with a protection update.

The convention below is defence in depth, not a substitute for server-side enforcement.

## Append-only carve-out: event/fabric commits

The squash/rebase-merge discipline above applies to **code and doc PRs only**. The git event
fabric (the substrate's append-only event log — see `docs/architecture.md` pillar 1) is
historically truthful by construction, so its commits are **never rebase- or squash-rewritten**:

- **Event/fabric commits** (files under `events/`): merge or fast-forward only; no force-push,
  no history rewrite, no deletion or modification of pushed event files. Pull with merge, not
  rebase — the merge commit preserves the real topology (truthfulness over linear aesthetics).
- **Code PRs may squash** as before; the carve-out protects only fabric history.

Optional hardening: a CI check rejecting diffs that delete or modify existing event files.
