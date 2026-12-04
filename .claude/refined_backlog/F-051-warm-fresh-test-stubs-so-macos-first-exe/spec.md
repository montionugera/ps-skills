---
title: "Warm fresh test stubs so macOS first-exec checks cannot hit 1-2s timeouts"
id: F-051
status: refined
from_idea: I-067
---

# Warm fresh test stubs so macOS first-exec checks cannot hit 1-2s timeouts

## Problem

Full Gate 2 for 1.23 failed three times on macOS while every file passes alone and all 45 files pass on Linux.
Failing: `test_progress_sync` (4), `test_ps_work::test_show_psrw_timeout_reports_unavailable`, `test_vault_recall`
(6-14), `test_dispatch_agy_worker::TestAgyIdleAndResume` (2). Errors: `herdr report-metadata timed out (>1.0s)`
before the stub ran its first line, `vault recall is down` (2 s engine timeout), `agy timed out after 2s`.

Root cause (measured): macOS runs a syspolicy check the first time a freshly written file carrying
`com.apple.provenance` is exec'd directly: 140-410 ms on an idle machine vs 5 ms afterwards, and it is
serialized system-wide. Gate 2 runs 7 workers that each write new stubs, so the queue pushes some first
launches past the 0.5-2 s budgets the production code (rightly) enforces.

## Sketch

- `tests/stub_exec.py::write_stub(path, text)`: write `#!/bin/sh` no-op, exec it once untimed, then rewrite the
  file in place with the real stub. Measured: the later exec of the rewritten file takes ~5 ms and runs the real
  content. Nothing from the real stub runs during the warm-up, so call logs stay exact.
- Use it at the stub sites of the four failing files. No production timeout changes, no gate edits, no skips.

## Acceptance criteria

- [ ] The four files pass alone on macOS and on Linux (python:3.13 container).
- [ ] Full Gate 2 (`GATE_FULL=1`) passes on this macOS host.
- [ ] Production timeouts in `bin/progress-sync`, `vault-recall.py`, `ps-work` and `dispatch-agy-worker` unchanged.
