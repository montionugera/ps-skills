---
title: "psrw worktree copy excludes secrets and Swift .build"
id: F-052
status: refined
from_idea: I-068
---

# psrw worktree copy excludes secrets and Swift .build

## Problem

`_seed_graft_if_present()` (`engine/ps-release-workflow/lib/git_ops.py`) runs `wt step copy-ignored` whenever the
parent checkout has a warm cache (`graft/`, `node_modules/`, ...). That runs on every `psrw claim`, `new-release`
and `hotfix`. Two real incidents:

- **gc-deploy F-022:** git-ignored `secrets/.env.auth.prod`, `secrets/.env.backup.prod` and
  `secrets/.rebuild-prod-secrets.json` were copied into the linked feature worktree, because
  `_WT_DEFAULT_EXCLUDES` has no secret patterns.
- **joy-design F-112 and `_release`:** SwiftPM's ignored `.build/` (module caches with hard-coded parent paths) was
  copied, and `swift test` failed until `.build/` was deleted by hand.

Probed on this host with `wt v0.81.0`: `step.copy-ignored.exclude` patterns only match the entries git lists. When
git collapses an ignored parent directory (`packages/`, `sub/`), the whole directory is copied, so
`packages/swift/.build/`, `nested/secrets/` and `sub/deep.key` leak even with `**/` patterns. Excludes alone
cannot close the hole.

## Why now

Production secrets already landed in a worktree once. Every claim in a repo with `graft/` repeats the risk.

## Sketch

1. Add `secrets/`, `*.prod`, `.env*.prod`, `*.key`, `*.pem`, `*secret*.json` and `.build/` to `_WT_DEFAULT_EXCLUDES`
   (one tuple feeds both the wt config and the strip).
2. After `wt step copy-ignored` (pass or fail), strip what slipped through: list the target's untracked entries
   (`git ls-files --others --directory`; a fresh worktree has nothing untracked except what wt copied), walk them,
   and remove every file matching a secret pattern and every `secrets/` or `.build/` directory. Never descend into
   warm-cache directories (`graft`, `node_modules`, `target`, `.svelte-kit`, `.next`, `.turbo`, `vendor`).
   Tracked files are never listed by `ls-files --others`, so they cannot be removed.
3. Keep `timeout=30`; when `wt` is absent or fails, worktree creation still succeeds.
4. One README bullet.

## Acceptance criteria

- [ ] `_WT_DEFAULT_EXCLUDES` contains `secrets/`, `*.prod`, `.env*.prod`, `*.key`, `*.pem`, `*secret*.json`, `.build/`.
- [ ] With a stubbed `wt` that copies collapsed ignored dirs, a new worktree has none of `secrets/.env.auth.prod`,
      `secrets/.rebuild-prod-secrets.json`, `foo.key`, `cert.pem`, `.env.prod`, `packages/swift/.build/`.
- [ ] The same holds with the real `wt` binary (test skips when `wt` is not installed).
- [ ] Tracked files named like secrets (`example.secret.json`, files in a tracked `config/` dir) survive.
- [ ] `graft/` and `node_modules/` (including a `.pem` inside `node_modules/`) are still copied.
- [ ] A failing or missing `wt` does not break worktree creation.
- [ ] `pytest -q` in `engine/ps-release-workflow`, Gate 1 and full Gate 2 pass.
