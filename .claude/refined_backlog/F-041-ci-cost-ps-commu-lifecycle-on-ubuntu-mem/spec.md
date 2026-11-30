---
title: "CI cost: ps-commu lifecycle on ubuntu, memory-aware gate slots, gate timing log"
id: F-041
status: refined
from_idea: I-056
---

# CI cost: ps-commu lifecycle on ubuntu, memory-aware gate slots, gate timing log

## Problem

- `.github/workflows/ps-commu-lifecycle.yml` runs on `macos-latest` (10x Linux minutes) only because
  `init.sh` and `lifecycle_test.sh` call BSD `stat -f`. On GNU, `stat -f %m <dir>` prints filesystem
  info to stdout before failing, so the `|| stat -c %Y` fallback in `init.sh` yields a garbage mtime.
- `lib/gate_lock.py` always allows 2 concurrent gates. With an iOS simulator booted, or swap already
  under pressure, two heavy gates thrash the Mac.
- Nobody knows how long Gate 1 / Gate 2 take per repo, so there is no data to tune slots or gates.

## Why now

GitHub Actions budget has been exhausted since 2026-11-27; the user approved this fix on 2026-11-30
(CI cost brief, section A). Never add GitHub-hosted `macos-*` runners.

## Sketch

1. `common.sh` gets `path_mtime` / `path_mode` helpers that detect GNU vs BSD `stat` once. `init.sh`
   and `lifecycle_test.sh` use them. The workflow runs on `ubuntu-latest` and installs `lsof` if missing.
2. `gate_lock`: when `PSRW_GATE_SLOTS` is unset, pick 1 slot if any iOS simulator is booted
   (`xcrun simctl list devices booted`) or swap used > 70% (`sysctl vm.swapusage` on macOS,
   `/proc/meminfo` on Linux); else 2. Explicit env wins. Print the chosen count and reason once.
3. `lib/gate_times.py` appends one JSON line per real gate run (repo, gate, feature, start, duration_s,
   result) to `~/.cache/psrw/gate-times.jsonl` (override `PSRW_GATE_TIMES`). Gate 1 (ship, sync-main)
   and Gate 2 (promote) record it. `psrw gate-times [-n N]` prints the last N runs.

## Acceptance criteria

- [ ] `bash skills/ps-commu-explain/tests/lifecycle_test.sh` passes on macOS and in an `ubuntu` container.
- [ ] The workflow has no `macos-*` runner; it runs on `ubuntu-latest`.
- [ ] Unset `PSRW_GATE_SLOTS`: booted simulator → 1, swap > 70% → 1, neither → 2; set env always wins;
      the choice and reason are printed once to stderr (unit tests with the probes stubbed).
- [ ] Each Gate 1 / Gate 2 run appends one valid JSON line with the six fields; a write failure never
      fails the gate (unit tests).
- [ ] `psrw gate-times -n 5` prints the last 5 runs; an empty or missing log prints a friendly line.
- [ ] Engine `pytest -q` and repo `python3 -m unittest discover -s tests` pass; README documents the
      verb and env vars.
