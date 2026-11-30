---
title: "Gate 2 runs exactly what CI runs; psrw hotfix branches from origin/main"
id: F-037
status: refined
from_idea: I-052
---

# Gate 2 runs exactly what CI runs; psrw hotfix branches from origin/main

## Problem

- 2026-11-29: release 1.14 passed Gate 2 locally and reached main with CI red. `tools/vault-engine/test_e2e.sh` runs in CI (`.github/workflows/ci.yml:82`) but `scripts/integration.sh:79-80` leaves it "manual". Gate 2 and CI each keep their own hand-written list of commands, so they drift. Also missing from Gate 2 today: the `.github/scripts` guard self-tests and `check_test_coverage.py`, `skills/ps-interactive-learning-builder/tests`, and the React template build.
- PR #54: `psrw hotfix` creates the hotfix branch from the local `main` (`engine/ps-release-workflow/scripts/hotfix.py:38`, `add_worktree_new_branch(..., "main")`) without fetching, so unpushed or stale local commits ride into a PR on a public repo.

## Why now

Both happened this week. The owner asked for root-cause fixes, not another entry on a list that can drift again.

## Sketch

- One source of truth for CI commands: `scripts/ci.sh <job>` holds each CI job's commands (same job ids as ci.yml). Every ci.yml job step calls `scripts/ci.sh <job>` (setup steps such as checkout, setup-python/go/node, pip install stay in YAML). `scripts/integration.sh` Gate 2 runs `scripts/ci.sh all` in place of its own list, keeping what it adds beyond CI (e.g. `go test -race`).
- A parity test (in `.github/scripts`, run by the "every test file runs in CI" job) fails when a ci.yml job has a non-setup `run:` step that is not `scripts/ci.sh <its job>`, or when `scripts/ci.sh` has a job no workflow calls.
- `psrw hotfix` runs `git fetch origin main` and branches from `origin/main`. If the fetch fails it stops with a clear error and creates nothing. If local `main` has commits not on `origin/main`, it prints them as a warning.

## Acceptance criteria

- [ ] Every non-setup `run:` step in `.github/workflows/ci.yml` is `scripts/ci.sh <job>`; the parity test fails on a fixture ci.yml with a raw command step, and on a `scripts/ci.sh` job no workflow calls.
- [ ] `scripts/integration.sh` Gate 2 runs `scripts/ci.sh all`, so `tools/vault-engine/test_e2e.sh` and every other CI job run in Gate 2; the "manual" note for test_e2e.sh is gone (sync-harness.sh stays manual: it is not in CI).
- [ ] `bash -n scripts/ci.sh` passes and `scripts/ci.sh all` passes locally.
- [ ] `psrw hotfix <desc>` creates the branch from `origin/main` after a fetch: a test with a local `main` one commit ahead of `origin/main` shows the hotfix branch does not contain that commit, and the warning lists it.
- [ ] When `git fetch` fails (no remote), `psrw hotfix` exits non-zero and creates no worktree and no branch.
- [ ] README.md and `engine/ps-release-workflow/docs/lifecycle.md` describe the new behaviour.
