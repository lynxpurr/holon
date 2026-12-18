# FABRIC-002 — Fabric.init() repo isolation fix

> Status: IMPLEMENTED (2026-10-10) — spec reviewed as DRAFT v1 (2026-10-10, seat_a).
> Source: issue #14 (exposed by the OTEL-001 smoke run). Micro-batch, single-function change.

## 1. Goal

`Fabric.init(repo_path)` must guarantee the initialized git repo is exactly `repo_path/.git`.
The old probe (`git rev-parse --git-dir` from repo_path, init only on failure) succeeds inside
any directory nested in another git repository — so events were silently committed into the
outer repo (the OTEL-001 smoke finding).

## 2. Fix semantics

1. **Probe isolation:** if `repo_path/.git` does not exist, run `git init` **with cwd=repo_path**
   (never rely on upward `git rev-parse` discovery); after init, assert the resolved `--git-dir`
   is a direct child of `repo_path` — if not, raise `FabricInitError` (clear message, no silent
   hijack; this also catches environment redirects such as a leaked `GIT_DIR`).
2. **Existing repo case:** if `repo_path/.git` exists (dir or worktree-style file), proceed as
   before (identity config only).
3. **Nested case safety:** if cwd-of-caller is inside another repo but `repo_path` itself has no
   `.git`, the new repo must NOT inherit or touch the outer repo's config.

## 3. Acceptance

- [x] init inside a temp dir nested inside another git repo ⇒ events commit to the temp repo
      only; outer repo log unchanged; outer config byte-identical
- [x] init where upward discovery WOULD find a parent repo but `repo_path/.git` absent ⇒
      fresh isolated repo (no hijack; precondition asserted in-test)
- [x] leaked-`GIT_DIR` redirect refused with `FabricInitError`, nothing created at `repo_path`
- [x] existing `repo_path/.git` (dir, idempotent re-init) and worktree-style `.git` file accepted
- [x] regression: full existing test suite green (87 passed)

## 4. Gates

Micro-batch, G1/G2 ride-along. Rollback: single-function change + tests; revert trivial.
