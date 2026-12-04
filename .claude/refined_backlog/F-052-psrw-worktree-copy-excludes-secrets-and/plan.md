# psrw worktree copy excludes secrets and Swift .build Implementation Plan

1. `lib/git_ops.py`: `_SECRET_AND_BUILD_EXCLUDES` tuple feeds `_WT_DEFAULT_EXCLUDES` (built with `json.dumps`) and
   `_strip_copied_secrets()`, called in `_seed_graft_if_present()` after `wt step copy-ignored` (pass or fail).
   The strip lists `git ls-files --others --directory` in the fresh target, skips warm-cache dirs, removes
   matching files and `secrets/` / `.build/` dirs. Verify: `pytest -q tests/test_git_ops.py`.
2. `tests/test_git_ops.py`: excludes contents; stubbed leaky `wt` (copies every ignored entry); real `wt`
   (skip if absent); failing `wt`. Mutation check: disable the strip call, the leak tests must fail.
3. README bullet. Gate 1, full Gate 2, ship, promote with Gate 2.
