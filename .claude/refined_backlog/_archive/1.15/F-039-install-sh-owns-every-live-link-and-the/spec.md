---
title: "install.sh owns every live link and the distill schedule; tests never touch the real home"
id: F-039
status: refined
from_idea: I-054
---

# install.sh owns every live link and the distill schedule; tests never touch the real home

## Problem

Root-cause investigation, 2026-11-30, of two 2026-11-29 incidents:

1. At the 1.14 promote, `~/.local/bin/vault-distill`, `~/.claude/hooks/vault-recall.py` and `~/.gemini/config/hooks/vault-recall.py` broke because they pointed into `.claude/worktrees/_release`, which promote deletes. Causes:
   - Two were hand-made with `ln -sfn` by agent sessions during the F-027/F-029 go-live (2026-11-11); the F-029 plan told the agent to link to `_release`.
   - The third was made by a test: `skills/ps-interactive-learning-builder/tests/test_skill.py` `_run_installer` (lines ~36-52) overrides only `CLAUDE_HOME`, `AGENTS_HOME`, `BIN_HOME`, so running it from `_release` ran that worktree's `install.sh` against the real `HOME`, `GEMINI_HOME`, `CODEX_HOME`, `CURSOR_HOME`.
   - `install.sh` `link()` (lines ~68-90) never replaces an existing link ("foreign symlink" warning, hidden by `ps-skills-sync` via `2>/dev/null`), and `REPO` is the script's own directory (line 29), so running it from a worktree links into that worktree and re-running it from main never repairs anything.
2. `~/Library/LaunchAgents/local.vault-distill.plist` was overwritten on 2026-11-28 20:48 with 23 bytes (`{"Hour":23,"Minute":40}` as JSON). The writer was not found; the plist's only installer, F-030 `install-schedule.sh`, was never committed (copy: `~/.local/state/review-ledger/baseline-2026-11-28/F-030-untracked-install-schedule.sh`), so nothing could recreate or check the job.

## Why now

The owner asked for root-cause fixes. A doctor warning alone would only detect the next break.

## Sketch

- `install.sh` resolves `REPO` to the main checkout (`git rev-parse --path-format=absolute --git-common-dir`, parent dir) even when run from a worktree, and says so.
- `install.sh` `link()` replaces an existing symlink whose target resolves into any `.claude/worktrees/` path or into a missing path, and reports each replacement; links to anything else outside the repo stay untouched (foreign) as today.
- `bin/install-schedule.sh` (tracked) installs `local.vault-distill` exactly as the F-030 copy does; `install.sh` runs it on macOS when `launchctl` exists and the plist is missing or fails `plutil -lint` or lacks `Label`/`ProgramArguments`. Re-running is safe.
- `test_skill.py` `_run_installer` sets `HOME` and every `*_HOME` the installer reads (`grep -n '_HOME=' install.sh`) to a temp dir, so no test can touch the real home.
- `ps-skills-doctor` reports as an issue: any live link (the paths install.sh manages) that resolves into `.claude/worktrees/` or is dangling; a vault-distill plist that fails `plutil -lint`, lacks `Label`/`ProgramArguments`, or whose program differs from `launchctl print`.
- lifecycle.md / README: live tools are linked only by `install.sh` from the main checkout; never `ln -s` into a worktree.

## Acceptance criteria

- [ ] Running a copy of `install.sh` from a worktree (test: throwaway repo + worktree + temp HOME) creates links into the main checkout, not the worktree.
- [ ] Given a temp HOME with a link into `<repo>/.claude/worktrees/_release/...` and a dangling link, `install.sh` re-points both at the main checkout and prints each; a link to an unrelated outside path is left alone.
- [ ] `test_skill.py` installer runs set `HOME` and every `*_HOME` the installer reads to temp paths (test asserts the env), and the suite passes.
- [ ] `bin/install-schedule.sh` is tracked, `bash -n` clean, writes a plist that passes `plutil -lint` with Label `local.vault-distill` and ProgramArguments `~/.local/bin/vault-distill`; a test runs it against a temp HOME with `launchctl` stubbed.
- [ ] `ps-skills-doctor` flags (test with a temp HOME): a live link into `.claude/worktrees/`, a dangling live link, a plist that is JSON or lacks Label.
- [ ] README.md and lifecycle.md state that live links come only from `install.sh` on the main checkout.

## Changes after review (2026-11-30)

- A dangling link is replaced only when its old target was under this repo or one of its worktrees; any other dangling or foreign link is kept and printed as `preserve`, so `install.sh` never deletes a link another project or the owner made (security review). After moving the clone, run `install.sh --force` once.
- `install.sh` reinstalls the schedule only when the plist file itself is missing or broken. A job that is not loaded, or a plist whose program is missing, is reported by `ps-skills-doctor`; reinstalling cannot fix those and would loop on every sync.
- `install-schedule.sh` restores the previous plist after a failed bootstrap only if that plist was valid.
- `ps-skills-sync` passes install.sh's warnings on stdout so the SessionStart hook shows them.
