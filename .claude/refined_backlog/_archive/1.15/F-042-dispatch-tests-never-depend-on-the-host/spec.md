---
title: "dispatch tests never depend on the host's free disk"
status: refined
id: F-042
from_idea: I-058
---

# dispatch tests never depend on the host's free disk

## Problem

2026-12-01: promoting 1.15 failed Gate 2 twice with 66 failures in `tests/test_dispatch_agy_worker.py` (52) and `tests/test_dispatch_verify.py` (14), all exit 14 `DISK_LOW: <n> GB free < 40 GB`. `bin/dispatch-agy-worker` refuses to run below 40 GB free on the cwd filesystem (`check_disk`, ~line 177) unless `DISPATCH_IGNORE_DISK=1`. The tests run the real CLI, so their result depends on the Mac's free disk, which moved from 46 GB to 36 GB during one Gate 2 run. This is the root of the "Gate 2 flakes under load" note.

## Acceptance criteria

- [ ] Both test modules set `DISPATCH_IGNORE_DISK=1` for every CLI run they make (module setup, restored afterwards), including runs with a hand-built env.
- [ ] With the host under 40 GB free, `python3 -m pytest tests/test_dispatch_agy_worker.py tests/test_dispatch_verify.py -q` passes (before the fix it fails with DISK_LOW).
- [ ] The disk guard itself keeps a test: a CLI run without the override and with a stubbed low `shutil.disk_usage` exits 14.
