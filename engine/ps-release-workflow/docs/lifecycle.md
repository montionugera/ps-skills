# ps-release-workflow — lifecycle mechanics

Single source of truth for the explanatory mechanics behind the skills. Skills link
here rather than restating. Anything that changes what an agent *does* (flags,
recovery steps) stays inline in the skill, not here.

## D11 backlog routing
<a id="d11-backlog-routing"></a>

Backlog metadata — `idea_backlog/`, `refined_backlog/`, and both `_catalog.json`
files — is committed onto the `release/<v>` branch through the long-lived `_release`
worktree, never through the main checkout. This keeps backlog churn off `main`, lets
the guard hold `main` read-only for the whole release, and still records every
idea / refine / claim / ship as a real commit on the release branch.

Source of truth for release state: the `_release` worktree's `.release.json`. For a
repo that has promoted at least once, `main`'s copy carries only the last-promoted
version — see `lib/backlog_paths.py:14-20`.

## Gates
<a id="gates"></a>

**Gate 1 — `scripts/precheck.sh`**, run by `ship`. Resolved from the tree whose code
it verifies: the feature worktree pre-merge, then re-run from the `_release`
worktree post-merge to verify the combined result (a failure there rolls the merge
back) — never the main checkout, whose script may differ (audit A5). A missing
`precheck.sh` is a loud stderr warning, not an error, so repos without one keep
working.

*Opt-in pass cache (Gate 1 only).* With `"gate_cache": {"enabled": true, "ttl_hours": 24}`
in `.release.json`, a precheck that already PASSED on an identical git tree
(`HEAD^{tree}` + a hash of the precheck script) within the TTL is skipped with a
`gate cache HIT` line; FAIL results are never cached. Absent => behaviour unchanged.
Force a real run with `psrw ship|sync-main --no-gate-cache` or `PSRW_GATE_CACHE=off`.
Never applies to Gate 2, integration or promote. The key also includes the commit of
`origin/main` (else `main`, else `none`), so a moved main misses. A dirty tree (including
assume-unchanged / skip-worktree edits), a tree that changes during the run, or an invalid
`ttl_hours` (≤0, negative, non-numeric, bool, NaN/inf; only a *missing* key means 24h)
disables caching and runs the gate.
**Risks:** env drift on an unchanged tree; a skipped re-check; prechecks that compare
against another ref (migration numbering, codegen drift, diffs vs a ref other than
`origin/main`/`main`) give different answers for the same tree once that ref moves —
`sync-main` and a re-ship are exactly that case; uninitialised submodules / LFS objects;
files sourced from outside the tree. For any of those use `--no-gate-cache`. More in
`lib/gate_cache.py`.

*Nothing that takes a repo lock runs inside a gate.* `psrw idea`, `refine`, `claim`, `unclaim`,
`epic open`/`fanout`/`verify`/`sync`, `gc --apply`, `sync`, `ship`, `sync-main` and `promote` exit 1 when started inside a
gate slot (from a gate script or under `psrw-gate-exec`): the command that holds the lock may be waiting for that
slot. A gate script therefore only checks; it never drives the workflow (README, "Gate concurrency").

*Gate weight (Gate 1 only).* Gates queue for a machine-wide slot (README, "Gate concurrency").
With `"gate_weight": "light"` in `.release.json`, Gate 1 runs in the light pool and no longer
waits behind other repos' heavy gates. Absent, `"heavy"` or anything else => heavy, the
behaviour before the pool existed; a value that is neither prints a notice. `ship` reads the key
from the `_release` worktree for both of its Gate 1 runs, so one commit on the release branch
changes every lane at its next gate, and a feature that edits the key changes nothing until it
has merged. Declare
light only when Gate 1 finishes within about two minutes on an idle machine and starts no
engine, compiler toolchain, container, browser or simulator (Godot, Blender, cargo, `go test`,
Docker, Playwright, Xcode). Light gates run on top of the heavy ones, so a mislabelled gate takes
the memory the heavy cap was protecting. A light gate that runs longer than 300 s prints a
warning. Every row of the timing log records `weight` and `wait_s`; check real durations with
`psrw gate-times`. Gate 2 and `psrw-gate-exec` are always heavy.

**Gate 2 — `scripts/integration.sh`**, run by `promote` from the `_release` worktree,
**on by default**. Opt out with `--no-gate2`. If the gate is requested and the script
is missing, promote refuses — it never silently skips. `--allow-missing-gate2`
proceeds UNVERIFIED, for repos that never had one.

**Skipped is not passed.** A check that applies but does not run prints `[gate-skip] <check> <reason>`
at the start of a line. Gate 1 and Gate 2 output is streamed live and copied to
`~/.cache/psrw/gate-logs/<repo>-<gate>-<start>.log`, and each timing row carries `skips`,
`changed_files` and `tier` (`full` for Gate 2 or `PRECHECK_FULL=1`, else `scoped`). Gate 1 only
records skips. Gate 2 fails on any skip even when the script exits 0, and also when its output
cannot be counted: an unreadable or incomplete log (partial log is kept beside a `.incomplete`
marker), a failed open/write/reader, or a background process that still holds the output pipe.

**Nightly full run.** `scripts/atlas_nightly_runner.py` (`--dry-run` to preview) runs full precheck
and integration on each Atlas repo's `_release` head under the `_release` lock, logs
`gate="nightly"`, fails on any skip or when `_release` is dirty or moves, and records a
`nightly-selector-hole` incident when code that passed a scoped Gate 1 fails. Schedule it with
`scripts/com.joymify.atlas-nightly-gates.plist` (03:30).

The stamped template leaves its slots empty. In a repo whose CI is the source of truth for
its test commands, point the slot at one script that CI also calls (ps-skills does this with
`scripts/ci.sh all`) so Gate 2 cannot drift from CI.

`--deploy` (local prod-style deploy) is opt-in and repo-specific. It runs from the
`_release` worktree, because the shared local DB may already be migrated ahead of
`main` by the release's own migrations. `ship`'s post-merge deploy never
skips silently: with no deploy script at `hooks.deploy_local` (default
`scripts/deploy-local.sh`) it prints `no local deploy configured: add
scripts/deploy-local.sh or hooks.deploy_local`, a notice distinct from the
`--no-deploy` one.

### Main sync: hotfixes reach the open release
<a id="main-sync"></a>

A hotfix squash-merged to `main` while `release/<v>` is open does not reach the release
by itself, so anything run from `_release` (Gate 1, the local deploy, Gate 2, the promote
PR) would run without it. `lib/main_sync.py` merges `main` (`origin/main` after a fetch
when an origin exists) into `release/<v>` in the `_release` worktree, under its file lock:

- **`ship`** syncs before merging the feature, so Gate 1 verifies release + hotfix +
  feature. Any failure resets to the pre-ship head, undoing sync and merge together.
  Its post-merge deploy re-checks and **refuses** a release still behind `main`.
- **`promote`** syncs first, before the epic gate, `--deploy` and Gate 2.
- **`psrw sync-main`** (alias `psrw hotfix --sync-release`) syncs on demand, e.g. as the
  last step of the hotfix flow, then runs Gate 1 from `_release` on the synced tree and
  rolls the sync back if it fails. `--deploy` then runs the local deploy. It refuses while
  the release is frozen for promote, which syncs `main` itself.
- **`psrw status`** shows `N behind origin/main (hotfix pending sync; run psrw sync-main)`
  against the cached ref, without fetching.

A conflict aborts the merge, leaves `release/<v>` untouched and prints the exact
`cd <_release> && git merge origin/main` to run. So does a `main` change to release
bookkeeping (`.release.json`, the backlog dirs, `.claude/state/`), which must never be
auto-merged over the release's own copy; its command keeps the release's copy of those
paths (`git merge --no-commit`, then `git checkout HEAD -- <paths>`). A failed fetch warns
that the comparison uses the last-fetched `origin/main`.

### Release integrity guards

`lib/release_integrity.py` refuses, read-only, the ships and promotes that would silently lose
code or land an empty release. Bookkeeping means `.release.json` and `.claude/{idea,refined,epic}_backlog/`
and `.claude/state/` (the same paths main sync treats as bookkeeping); other `.claude/` files such
as `team-org.json` or `skills/` count as real changes.

- **Ship, before Gate 1:** the feature worktree must be attached to `feat/<F-NNN>` at that
  branch's tip (a detached HEAD prints a recovery command that never moves the branch backwards),
  and the tip must be at least one commit and one net changed file ahead of `release/<v>`, not
  only bookkeeping. A feature already catalogued shipped whose recorded `shipped_sha` (full or
  short) is the tip and is merged re-ships idempotently, and so does a tip already merged as a
  branch whose catalog write was lost to a crash (it then records the new `shipped_sha`). A release ref that does not resolve fails
  closed. Under the `_release` lock, right before the merge, ship re-checks that the worktree HEAD
  and the branch still equal the guarded tip, then re-runs the whole guard against the release
  HEAD after the main sync, so a branch moved during Gate 1, or a tip another ship or sync already
  absorbed, is refused and the release reset to its pre-ship head. "Changed" means what the merge
  would change on `release/<v>` (via `git merge-tree`), so commits the release already has never count.
- **Promote, before the deploy and Gate 2:** `release/<v>` must differ from `main` by more than
  bookkeeping, and every refined-catalog row shipped on this release needs a `shipped_sha` that
  exists, is merged into `release/<v>`, and is not already on `main`. Rows with no release recorded
  (legacy) may lack `shipped_sha`; rows of other releases are ignored. A refusal raises
  `ReleaseIntegrityError` (Gate 2 never ran).
- `--allow-backlog-only` (both verbs) is the escape hatch for an intentional bookkeeping-only
  ship or promote. On ship it never bypasses the worktree/branch or empty-diff checks; on promote
  it also skips every per-feature `shipped_sha` check (an empty diff still refuses).

### Epic gates: G-E2 and G-E3

An **epic** (`E-NNN`) is one outcome delivered by several features. Its gates run a
repo-supplied outcome check (`hooks.epic_check`, default `scripts/epic-check.sh`, the
fourth key in the `hooks` block below) against the *combined* release tree. An epic is
**complete** when every idea tagged to it (`epic_children`) has been refined, and every
resulting feature has `status` `shipped`/`promoted` *and* `release_version` equal to the
release under test (both fields are needed because `unclaim` clears the claim but leaves
`release_version` set). Completeness gates the automatic runs: `ship` only triggers the
check once the epic is complete, and `promote` refuses an incomplete one. The hand-run
`psrw epic verify` does not check completeness at all.

- **G-E2 (ship-time).** When a `ship` makes its epic complete, that ship wins a
  compare-and-set (`open`/`failed_verification` to `verifying`), commits the claim on
  `release/<v>`, then runs the check **outside** the shared lock. `psrw epic verify E-NNN`
  runs the same claim-and-check path by hand, without a completeness check; `--force`
  also reclaims a stale `verifying` (a hard-killed run) or re-checks a `verified` epic. A failing check records
  `failed_verification` and warns; the merge that triggered it still stands.
- **G-E3 (promote-time).** `promote` runs `check_epics` first, before Gate 2, for every
  epic with a feature shipped into this release. An incomplete epic refuses the
  promote; `--allow-split-epic` instead records `split_approved_by` permanently
  (exempting the epic from later releases too) and lists it in the PR body. A
  complete epic that is not `verified`, or whose verification is stale, is re-checked.
  *Fresh* means only psrw's own `.claude/epic_backlog` bookkeeping changed since
  `verified_sha`; any other change re-runs the check. A missing epic-catalog entry
  refuses outright. `--allow-split-epic` never overrides a failed outcome check.
- **Environment.** The hook runs in a throwaway worktree detached at the captured sha,
  never in `_release`, with `PSRW_EPIC_ID`, `PSRW_EPIC_FEATURES` (comma-separated
  `F-NNN`), `PSRW_EPIC_SHA`, `PSRW_RELEASE_VERSION`, and `PSRW_EPIC_DIR` (output copied
  into the epic folder afterward). A missing hook warns loudly on stderr and skips —
  completeness is still enforced at promote — exactly like Gate 1.
- **Demotion.** `unclaim` of a feature whose epic is `verified` demotes the epic to
  `open` (clearing `verified_sha`, `verifying_sha`, `release_version`), because the
  completeness the verification vouched for is gone.

### Epic run: the sanctioned auto-chain

`ps-release-workflow-epic-run` chains refine, claim, implement, review and
`ship --no-deploy` over an epic's slices, one at a time. It is the one exception to
"never auto-chain", and only for slices a human names in an explicit `--slices`
allowlist (approval lives in that list, not in any catalog field). It never runs
`promote`, `--deploy`, or a merge to main.
It stops at the first failed gate (refusal, unclean tree, failed review, failed ship)
and does not retry a ship blindly.

- **`psrw epic plan E-NNN --slices I-a,I-b`** is a read-only preflight. It prints each
  allowlisted slice in fanout order with `state` (`idea`, `refined`, `claimed`,
  `shipped`), `claimed_by` and next `action` (`refine`, `claim`, `resume`, `skip`). It
  refuses an epic that is `verified`, `promoted` or `verifying`; a slice that is not a
  child of the epic or is already promoted; an unshipped slice whose idea `spec.md` is
  still an untouched skeleton (already-shipped slices are skipped, not checked); and a repo with no Gate 1
  script unless `--allow-no-precheck` (ship would otherwise skip Gate 1 with only a warning). A `failed_verification` epic
  is allowed, with a note.
- **`psrw epic sync`**, run inside a claimed feature worktree, merges `release/<v>`'s
  HEAD into the feature branch under `file_lock(_release)`. Feature branches are cut
  from `main`, so without it slice N cannot see slices 1..N-1 or its own spec and plan.
  It prints `base` (the release HEAD merged; `git diff <base> HEAD` is the slice's own
  work) and `sha` (the post-merge HEAD). A conflict aborts the merge and leaves the
  feature claimed; a dirty tree is refused.
- **State** lives only in the catalogs. There is no run lock, so two chains on one epic
  are unsupported, and re-running the same command resumes at the first unshipped
  slice. Gate 1 runs twice on the combined tree per slice, so each ship is slower.

### Overriding the gate scripts: the `hooks` block

A repo whose scripts do not live at the default paths can redirect them with an
optional `hooks` object in `.release.json`. Four keys, each with a default:

| key | default | used by |
| --- | --- | --- |
| `precheck` | `scripts/precheck.sh` | Gate 1, `ship` |
| `integration` | `scripts/integration.sh` | Gate 2, `promote` |
| `deploy_local` | `scripts/deploy-local.sh` | the local deploy in `ship` and `promote --deploy` |
| `epic_check` | `scripts/epic-check.sh` | G-E2 (`ship`, `epic verify`) and G-E3 (`promote`) |

```json
{ "version": "1.4", "in_progress": true,
  "hooks": { "integration": "ci/integration.sh" } }
```

Fallback is **per key**: the example above still resolves Gate 1 to
`scripts/precheck.sh`. A repo with no `hooks` block behaves exactly as it did
before the block existed — every one of the toolkit's own repos is in that state.

Values must be **relative paths that stay inside the tree**. An absolute path, a
`~` prefix, a `..` segment, a symlink resolving outside the tree, a NUL byte, or a
present-but-unusable value (`""`, `null`, a number) is a **hard error naming the
offending key** — never a silent fallback to the default, because the value is
executed and a silent fallback would hide a misconfigured or hostile gate. Only an
absent key falls back. `ship` refuses the merge on a bad `precheck`, rolling back if
the merge already landed; `promote` refuses on a bad `integration` or `deploy_local`;
a bad `deploy_local` found by `ship` refuses only the post-merge deploy, since the
merge has already succeeded by then.

Each hook is read from **the tree that will execute it**, not a fixed checkout:
Gate 1 from the tree being verified (the feature worktree pre-merge, `_release`
post-merge), Gate 2 and both deploys from `_release`. `.release.json` is committed,
so its `hooks` block legitimately differs per branch.

## Promote sequence
<a id="promote-sequence"></a>

`psrw promote` is PR-based by default and is **not** the terminal step:

1. `main` is synced into `release/<v>` (see [main sync](#main-sync)), then Gate 2 runs,
   then `--deploy` if given.
2. `release/<v>` is pushed and a PR to `main` is opened. Release state is finalized on
   the release branch only *after* the PR exists, so a failed `gh` call leaves the
   release in progress and promote can simply be re-run.
3. Promote stops there. A human reviews and squash-merges; that merge deploys prod.
4. **After the PR merges**, `psrw promote --cleanup-only <version>` is required: it
   marks features promoted, archives the `F-NNN` folders, prunes the per-feature and
   `_release` worktrees and branches, and finalizes `.release.json` on `main`.
   It verifies the PR is merged first and refuses otherwise, because deleting the
   remote release branch would auto-close an open PR. `--force-cleanup` is the explicit
   override.

**The release is frozen from the moment promote starts.** Promote records the freeze
in `.claude/state/release-freeze.json` under the `_release` lock, and `ship` checks it
under that same lock, so a ship either lands before promote starts (and is in the PR) or
is refused and told to ship into the next release. A finalized release (in-progress set
to false) is refused the same way. A promote that fails lifts the freeze, so fixes can
ship and promote can be re-run. That includes red checks under `--babysit`. On success the
freeze lasts until cleanup. `--babysit` also refuses to merge when the local release head
differs from the head it pushed for CI.

**Cleanup verifies what landed.** Before deleting anything, it checks every feature that
the release branch's catalog marks `shipped` on `<v>`. The feature's `shipped_sha`
(recorded by `ship`) must be an ancestor of the head that reached `main`. That head is
the one promote recorded when it pushed (or `--direct` squashed) the release, else the
PR's `headRefOid`, else `origin`'s `release/<v>`, so a host that auto-deletes merged
branches does not blind the check. An entry without `shipped_sha` (older psrw) is only
warned about, never reset. A feature that fails this check is stranded.
A feature whose presence cannot be proven either way (no `shipped_sha`, no merged head found, or the
ancestry check errored) is *unverified*: cleanup refuses before deleting anything and names it;
`--force-cleanup` proceeds after a manual check, and the final line then says "NOT verified"
instead of "Promoted".
Cleanup flags it loudly and resets it in `main`'s catalog to `claimed` (the worktree
survives) or `open`, with `release_version` cleared and `stranded_from: <v>` set. Its
branch and folder are kept, so the next release can ship it. Cleanup returns the list as
`stranded`.

Until cleanup runs, the next `psrw new-release` is blocked by the stale `_release`
worktree. `--babysit` performs steps 2-4 in one go: watch checks, finalize, merge,
clean up.

## State layout
<a id="state-layout"></a>

```
.release.json                         # version + in_progress (committed)
.claude/
  idea_backlog/
    _catalog.json                     # I-NNN registry (committed on release/<v>)
    I-NNN-<slug>/spec.md research.md
  refined_backlog/
    _catalog.json                     # F-NNN registry (committed on release/<v>)
    F-NNN-<slug>/spec.md plan.md
    _archive/                         # promoted/closed features
  epic_backlog/
    _catalog.json                     # E-NNN registry (committed on release/<v>)
    E-NNN-<slug>/spec.md verification.md
    _archive/<v>/                     # epics archived by cleanup
  state/claims.json                   # gitignored — F-NNN -> owner (+ session_id) map
  state/release-freeze.json           # gitignored — versions being promoted (ship refuses)
  worktrees/                          # gitignored
    _release/                         # long-lived, on release/<v>
    F-NNN-<slug>/                     # claimed feature worktree (owner marker)
```

Live tools, skills, and hooks are linked **only by `install.sh` from the main checkout** — never `ln -s` into a worktree under `.claude/worktrees/`, because promote and cleanup delete those directories and break live symlinks. Running `install.sh` from a worktree still resolves the main checkout and repairs any dangling or worktree-targeted managed links.

### Epics in the catalogs

Absent `epic` key means a legacy entry; nothing is migrated and every predicate
tolerates its absence. The link runs through the ideas: `psrw epic fanout E-NNN` mints
**one idea per slice** with `epic: E-NNN` (never a feature), and `refine` copies the
tag onto the resulting `F-NNN`. The epic entry holds `status` (`open`, `verifying`,
`verified`, `failed_verification`, `promoted`), `release_version`, `verified_sha` /
`verified_at`, the in-flight `verifying_sha`, and `split_approved_by`. Every write goes
through `mutate_state`, and each mutate+commit pair holds the `_release` file lock
(never across a hook run). `psrw status` adds an **Epics** section (slices shipped out
of slices minted) and warns when two or more siblings of one epic are claimed at once:
epic branches are cut off `main`, so siblings are developed blind to each other.

`--cleanup-only` archives the `E-NNN-<slug>/` folder to `epic_backlog/_archive/<v>/` for
each epic touched by the release, stamping it `promoted`. It leaves an incomplete epic
that is not split-approved un-archived, with a warning, rather than losing it.

The guard only intercepts Claude Code's own `Edit`/`Write`/`MultiEdit`/`NotebookEdit`
tool calls — it never sees a script's own file writes or `git commit` subprocesses,
so `ship`, `init`, `new-release`, and the rest were never subject to it in the first
place. The one place the toolkit sets `PS_RELEASE_WORKFLOW_SCRIPTED=1` is
`promote`'s `--direct` mode, defensively, before its post-squash-merge cleanup step
runs against the main checkout.

## Guard guarantees
<a id="guard-guarantees"></a>

The PreToolUse guard enforces exactly three things:

1. **No edits on the main checkout of an opted-in repo.** Claim a feature and edit
   inside the worktree it creates. This keys off filesystem location, not branch name,
   so checking out a hotfix branch in the main checkout is still blocked.
2. **Cross-machine claim safety.** A worktree claimed on another machine will not
   accept edits here.
3. **No hand-run git writes on `release/<v>`.** `scripts/release_git_guard.py`, a Bash
   PreToolUse hook, refuses `git merge|commit|cherry-pick|rebase|revert|reset|pull|am`
   in a checkout on a `release/*` branch of an opted-in repo (directory from `git -C`,
   the last `cd`, or the hook's cwd). Only psrw puts code there, because `ship` and
   `sync-main` also run Gate 1, the catalog and the local deploy; a hand merge skipped
   all three once and the owner's app never changed. psrw's own git runs as a child
   process and is unaffected. `--abort`/`--quit` pass; for the exact command psrw prints
   after a conflict, add `PSRW_ALLOW_RELEASE_GIT=1`. Work that is not a claimed feature
   goes through idea, refine, claim and `ship`, or a hotfix PR to `main` then `sync-main`.

It does **not** provide per-session isolation between two Claude sessions on the same
machine: claims are created with a machine-cached fallback id, so local sessions
normally resolve to the same owner. The ownership check protects against
cross-machine claims and hand-edited markers, not against two local sessions.
To narrow that gap, `claim` (and `claim --resume`) also records the harness session id
(`$CLAUDE_CODE_SESSION_ID`, else `$CLAUDE_SESSION_ID`) as `session_id` in
`claims.json` and the marker. `unclaim` warns when that id differs from the current
session's, and refuses a worktree with uncommitted or untracked changes — listing
each path — unless `--force` is given.

The guard is a read path: it never generates or persists an identity as a side effect.
It bypasses entirely when `PS_RELEASE_WORKFLOW_SCRIPTED=1`, warns but allows on a
marker-less legacy worktree, and allows the `_release` worktree silently.

## Main sync mechanics (Hotfix absorption)
<a id="main-sync-mechanics"></a>

Hotfixes merge directly to `main` via `psrw hotfix` and GitHub squash-merge. To prevent
branch divergence and avoid shipping stale or conflicting releases, `ps-release-workflow`
implements automated absorption from `main` into `release/<v>` under **Option D (Defense in Depth)**.

### Shared primitive (`lib/main_sync.py`)

- **`resolve_main_ref(repo, *, strict=False)`**: Fetches `origin/main` outside the lock (if a
  remote exists) and returns the ref to sync from (`origin/main`, or `main` without a remote).
  Never touches the main checkout. A failed fetch warns and falls back to the last-fetched
  `origin/main`; with `strict=True` (`psrw sync-main --strict`) it raises `MainUnreachableError`.
- **`cached_main_ref(repo)`** / **`missing_main_commits(tree, main_ref)`**: offline helpers —
  `status` uses them to report `N behind origin/main` without fetching.
- **`sync_main_into_release(repo, rel_wt, release_branch, main_ref=None)`** → commits absorbed:
  - Must be called under `file_lock(rel_wt)`.
  - **No-op check**: returns `0` when `release/<v>` already contains `main_ref`.
  - **Bookkeeping check**: inspects `git diff --name-only <merge-base> <main_ref>`. If `main`
    changed `.release.json`, `.claude/*_backlog/` or `.claude/state/`, raises
    `MainSyncConflictError` with a manual merge that keeps the release's copy.
  - **Merge**: `git merge --no-ff --no-edit -m "chore(release): sync <main_ref> into <branch>"`.
  - **Conflict handling**: aborts cleanly with `git merge --abort` and raises
    `MainSyncConflictError` listing the conflicting files and the exact manual command.

### Automated local ship (`psrw ship`)

1. Fetches `origin/main` outside the lock (`resolve_main_ref`).
2. Under `file_lock(rel_wt)`:
   - Refuses if the release is frozen (a promote is running).
   - Records `pre_sha = rev-parse HEAD`.
   - Calls `sync_main_into_release()`.
   - Merges `feat/F-NNN` into `release/<v>`.
   - Runs Gate 1 (`precheck.sh`) on the combined tree (`release + hotfix + feature`).
   - **Atomic rollback**: If Gate 1 fails or any error occurs, resets to `pre_sha` (`git reset --hard pre_sha`),
     cleanly undoing both the main sync and the feature merge.
3. After the merge, the local deploy is refused if a hotfix landed on `main` in the meantime
   (`psrw sync-main --deploy` absorbs and deploys it).
4. Emergency bypass: `--no-sync-main` skips the sync (and the post-merge behind-main deploy
   refusal), announces the skip, and reports `main_synced: null`.

### Promote parity enforcement & babysit race guard (`psrw promote`)

1. Freezes the release, then syncs `origin/main` into `release/<v>` before the epic gate, the
   deploy and Gate 2 (`integration.sh`), so every gate verifies the tree the PR will land.
2. Epic freshness check (`_verification_is_fresh`) recognizes the new content from `main` and
   triggers epic re-verification.
3. Sync disclosure is recorded in the PR body: `- Synced with origin/main@<sha> before Gate 2 (<N> commit(s) from main absorbed)`.
4. **Babysit race guard**: Under `--babysit`, after the CI checks pass, promote fetches
   `origin/main` again and refuses to merge if `release/<v>` is behind it (a hotfix
   squash-merged during CI), with instructions to re-run `promote`.
5. Emergency bypass: `--allow-stale-main` skips the sync and the race guard; the release goes
   to `main` exactly as it is.

### Standalone verbs

- **`psrw sync-main`**: On-demand sync of `main` into `release/<v>` with Gate 1 verification and atomic rollback.
  Supports `--deploy` and `--strict`; refuses while the release is frozen for promote.
- **`psrw sync`**: Generalizes `psrw epic sync` to allow any feature worktree to pull `release/<v>` into its branch.
  `claim` and `claim --resume` print `needs_sync` (true when `release/<v>` has commits the
  feature branch lacks, counted before the claim's own catalog commit), `release_ahead` (that count), `plan` (the feature's `plan.md` path)
  and `next` in their JSON line, plus a `run psrw sync` warning only when `needs_sync` is
  true. A fresh claim is cut from `main`, so its own spec and plan appear only after the
  sync. `--reopen` always reports `needs_sync: false`.
- **`psrw status`**: Checks cached ref (without network fetch) and warns if `release/<v>` is behind `origin/main`.
- **`psrw hotfix`**: Runs `git fetch origin main` and cuts `hotfix/<slug>` from `origin/main`, never from
  local `main`. Local `main` commits not on `origin/main` are listed as a warning and stay out of the
  branch. If the fetch fails (no remote, offline) it exits non-zero and creates no worktree or branch.
  Checklist prints step 8 hint pointing to auto-sync and `psrw sync-main` when release is in progress.

