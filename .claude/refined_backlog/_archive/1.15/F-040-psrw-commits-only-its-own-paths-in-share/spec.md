---
title: "psrw commits only its own paths in shared worktrees"
id: F-040
status: refined
from_idea: I-055
---

# psrw commits only its own paths in shared worktrees

## Problem

`lib/git_ops.py: commit_all()` runs `git add -A` in the shared `_release` worktree. On 2026-11-30 in
`quant`, commit `ee82a9f3` "add I-393" also swept in `I-392/spec.html`, a file another session had left
uncommitted. `commit_paths(cwd, message, paths)` already exists for this case, but every bookkeeping
step (idea, refine, claim, resume, unclaim, ship, epic open/fanout/verify, epic gate, promote finalize and
G-E3, new-release, init) still calls `commit_all`.

## Why now

Several sessions now share one `_release` worktree per repo. Each sweep puts someone else's half-written
work into an unrelated commit. The user approved the fix on 2026-11-30.

## Sketch

- Every `commit_all` call in `scripts/` and `lib/` becomes `commit_paths` with the exact paths the step
  wrote: the step's backlog folder(s), the catalog(s) it mutated, `.release.json` when it writes it.
- `commit_paths` skips hooks (`--no-verify`) by default, as `commit_all` did, so the migrated steps keep
  their hook behaviour. Its one existing caller (cleanup on main) keeps running hooks via `verify=True`.
- `commit_paths` prints one warning naming the other dirty files it left alone.
- `commit_all` stays only as a test helper, with a docstring saying so; a test fails if `scripts/` or
  `lib/` call it again.
- The "commit if the entry changed OR the worktree is dirty" (M-2) guards become an unconditional
  `commit_paths`: it already returns False when its paths are clean and still commits a stranded catalog.

## Acceptance criteria

- [ ] For each step (idea, refine, claim, claim --resume, unclaim, ship, epic open, epic fanout, epic verify,
      promote finalize, new-release, init), with an unrelated untracked file and an unrelated modified tracked
      file in the worktree, the step's own files are committed and both unrelated files stay uncommitted and
      byte-identical.
- [ ] `commit_paths` prints one warning naming the unrelated dirty files, and no warning when there are none.
- [ ] No module under `scripts/` or `lib/` calls `commit_all` (enforced by a test).
- [ ] The migrated commits skip hooks like before; the cleanup-on-main commit still runs them.
- [ ] The full engine suite (`pytest -q`) passes.
