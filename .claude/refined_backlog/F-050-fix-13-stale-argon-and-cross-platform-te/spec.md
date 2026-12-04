---
title: "Fix 13 stale Argon and cross-platform test failures"
id: F-050
status: refined
from_idea: I-066
---

# Fix 13 stale Argon and cross-platform test failures

## Problem

13 tests fail on `main` (CI run 47309068191; 11 of them on macOS too), so Gate 2 and the Linux
`dispatch-agy-worker (pytest)` CI job are red and releases go out with `--no-gate2`.

1. **10 stale Argon assertions** in `tests/test_dispatch_agy_worker.py`. Commit 4366040 made the AGY
   frontier default `gemini-4-neon-high` (`DEFAULT_AGY_THINK_MODEL` / `DEFAULT_AGY_CARBON_MODEL` in
   `bin/dispatch-agy-worker`); the `argon`, `gemini-4-argon[-medium|-thinking]`, `carbon`,
   `gemini-4-carbon[-medium]` aliases and `map_claude_to_agy_model("opus")` resolve to it. The tests
   still expect `gemini-4-argon-medium` / `gemini-4-carbon-medium`.
2. **1 stale banner assertion** in `tests/test_sync_agent_rules.py`: `bin/sync-agent-rules` writes
   `gemini-4-neon` in the AGY banner; the test expects `gemini-4-argon`.
3. **Disk guard test exits 10, not 14, on Linux.** `check_disk_preflight` runs after quota routing
   (`bin/dispatch-agy-worker` main). The test inherits the host's quota state: on a dev Mac quota is
   healthy, so the disk guard fires (14); on CI there is no agy/claude quota, so routing exits 10 first.
   The fixture is not hermetic; the guard itself is correct.
4. **Plist restore test fails on Linux.** `bin/install-schedule.sh` lints with `plutil`, which Linux
   lacks, so it exits 1 before writing the new plist. The test stubs `launchctl` but takes `plutil` from
   the host. Sibling tests stub `plutil` when absent with an always-pass stub, which would not work
   here: this test needs the broken previous plist to be *rejected*.

## Why now

Every release since 1.21 needed `--no-gate2`; a red main hides real regressions.

## Sketch

- Update the 10 + 1 assertions to the real Neon contract (`gemini-4-neon-high`, banner `gemini-4-neon`).
  Rename tests whose name claims an Argon outcome. Fix the stale `map_claude_to_agy_model` docstring.
- Disk test: give it a healthy agy quota state file and a hermetic env (as `TestCodexDisabled._run`
  does), so only the disk guard can stop it. No change to the guard or its ordering.
- Plist test: when `plutil` is absent, stub it with a real linter (python `plistlib.load`), so the broken
  previous plist is still rejected and never restored. macOS keeps using real `plutil`.
- No gate script edits, no platform skips, no weakened assertions.

## Acceptance criteria

- [ ] `pytest -q tests/test_dispatch_agy_worker.py tests/test_sync_agent_rules.py tests/test_install.py`: 0 failed on macOS.
- [ ] The disk-guard test passes with an empty `HOME` and `PATH=/usr/bin:/bin` (CI-like) and still asserts exit 14 + `DISK_LOW`.
- [ ] The plist test passes when `plutil` is not on PATH and still asserts the broken plist is replaced, not restored.
- [ ] `bash scripts/ci.sh test-coverage`, Gate 1 and full Gate 2 pass.
- [ ] GitHub Actions on the release PR: all jobs green, including Linux `dispatch-agy-worker (pytest)`.
