# ps-release-workflow

A "ship-the-release" workflow toolkit for Claude Code sessions. It opts a repo into a
disciplined lifecycle where ideas are captured, refined into plannable features, claimed
into isolated git worktrees (one owner per worktree), shipped into an in-progress release
branch behind a per-feature gate, and finally promoted to `main` behind a whole-release
integration gate. A PreToolUse guard enforces that edits only happen inside the worktree
you claimed, so parallel sessions can't stomp on each other or on `main`.

## Lifecycle

```
init            # once per repo — opt in
  └─ new-release      # open release/<v>, create the _release worktree
       ├─ idea             # capture I-NNN into the backlog
       │    └─ refine          # promote I-NNN → F-NNN (refined backlog)
       │         └─ brainstorm/plan  # fill F-NNN/spec.md + plan.md
       ├─ claim            # claim F-NNN → isolated worktree (owner marker)
       │    └─ implement       # build inside the worktree
       │         └─ ship           # Gate 1 → merge feature into release/<v>
       └─ promote          # Gate 2 → push release/<v> + open PR → main
            └─ cleanup         # REQUIRED after the PR merges: --cleanup-only <v>
```

`psrw` mirrors these steps as verbs: `psrw init`, `new-release`, `idea`, `refine`, `claim` (supports `--reopen`),
`ship` (auto-teardown unless `--keep-worktree`), `promote`, `unclaim`, `status` (surfaces reclaimable worktrees),
`hotfix`, `sync-main`, `gc` (safely prune eligible merged feature worktrees). The guard fires automatically on Claude's
own edit tools; see [`docs/lifecycle.md#guard-guarantees`](docs/lifecycle.md#guard-guarantees).

- **Warm caches, never secrets:** new worktrees get the main checkout's ignored caches (`graft/`, `node_modules/`,
  `target/`, ...) via `wt step copy-ignored`, but never `secrets/`, `*.prod`, `.env*.prod`, `*.key`, `*.pem`,
  `*secret*.json`, SwiftPM `.build/` or `.docker-data/`: they are excluded, and anything `wt` still copies inside a
  collapsed ignored directory is stripped afterwards, along with ignored compiled Mach-O/ELF executables outside the
  warm caches. Tracked files are never touched.

## Scripts

| Script | What it does |
| --- | --- |
| `init_repo.py` (`psrw init`) | Opt the repo in: create `.release.json`, backlog dirs, gitignore the state dir, stamp the gate-script templates (`templates/`, never over an existing script), install the routing convention. Once per repo. |
| `init_work_new_release.py` (`psrw new-release`) | Open `release/<v>`, mark `.release.json` in-progress, create the long-lived `_release` worktree. |
| `new_idea.py` (`psrw idea`) | Mint `I-NNN`, create the idea folder with spec/research skeletons, commit on `release/<v>`. |
| `promote_idea_to_refined.py` (`psrw refine`) | Promote `I-NNN` → `F-NNN`, carry the idea's content forward into the refined backlog, update catalogs. |
| `init_work_refined_backlog.py` (`psrw claim`) | Atomically claim `F-NNN` (or `--next`), create a per-feature worktree with an owner marker. Use `--reopen` to recreate the worktree for an already-shipped feature. |
| `ship_current_work_to_release.py` (`psrw ship`) | Run Gate 1 (`precheck.sh`), merge the feature branch into `release/<v>`, mark catalog shipped, and automatically tear down the worktree (unless `--keep-worktree`). |
| `promote_release.py` (`psrw promote`) | Run Gate 2 (`integration.sh`), push `release/<v>`, open a PR to `main` (default) or squash-merge locally (`--direct`). After the PR merges, `--cleanup-only <v>` archives + prunes. See *Promote lifecycle* below. |
| `unclaim.py` (`psrw unclaim`) | Abandon a claim, keeping the feature branch. |
| `status.py` (`psrw status`) | One-screen report of what is in flight, including reclaimable worktrees count. |
| `hotfix.py` (`psrw hotfix`) | Create a sibling hotfix worktree (`--sync-release` is an alias for `psrw sync-main`). |
| `sync_main.py` (`psrw sync-main`) | Merge `main` (hotfixes) into the open `release/<v>`, verify with Gate 1, roll back on failure; `--deploy` redeploys locally. |
| `gc_worktrees.py` (`psrw gc`) | Garbage collect and prune shipped/merged feature worktrees using rigorous safety (S1–S8) and liveness (L1–L3) checks. Report-only by default; `--apply` executes removal; `--force` overrides uncommitted/ignored/idle checks; `--json` emits machine-readable reports. L2 counts stopped containers too; `--apply` re-checks S1–S8 and L1–L3 inside each worktree's lock. `promote` runs the same non-`--force` apply after it unfreezes the release. |
| `gate_times.py` (`psrw gate-times`) | Print the last N (`-n`, default 20) Gate 1 / Gate 2 runs from the timing log, with mean and max seconds per gate. |
| `cleanup_legacy_worktrees.py` | Interactive GC of marker-less ("legacy") worktrees, showing merged-to-main status. |
| `guard_check.py` | PreToolUse hook: blocks edits on `main` of an opted-in repo, or in a worktree owned by another session. See *Guard guarantees* in `docs/lifecycle.md`. |

**Design gate:** Before shipping UI changes, `psrw ship` requires a non-empty `design-brief.md` and either `critique.md` or `design-critique.md` in the feature's refined backlog folder. Run the impeccable skill to create them. To bypass the gate, use `--skip-design-gate` with a reason, or set `design_gate` to `false` in `.release.json` to opt out for the release.

## Promote lifecycle

See [`docs/lifecycle.md#promote-sequence`](docs/lifecycle.md#promote-sequence) for the full
sequence — Gate 2, the PR-based flow, `--babysit`, and the required post-merge
`--cleanup-only <version>` step.

## State-file layout

See [`docs/lifecycle.md#state-layout`](docs/lifecycle.md#state-layout) for the full
directory layout: `.release.json`, `idea_backlog/`, `refined_backlog/`, and the gitignored
`state/` and `worktrees/` dirs.

Backlog metadata (`idea_backlog/`, `refined_backlog/`, catalogs) is committed onto the
`release/<v>` branch through the long-lived `_release` worktree rather than the main
checkout (decision **D11**) — see
[`docs/lifecycle.md#d11-backlog-routing`](docs/lifecycle.md#d11-backlog-routing).

See [`docs/lifecycle.md#guard-guarantees`](docs/lifecycle.md#guard-guarantees) for what the
guard actually checks. In short: it intercepts Claude Code's own `Edit`/`Write`/`MultiEdit`/
`NotebookEdit` tool calls only — a script's own file writes never go through it, with or
without any environment override — and its ownership check guards against cross-machine
claims and hand-edited markers, not against two local Claude sessions (claims are created
with a machine-cached fallback id, so local sessions normally resolve to the same owner).
The one place the toolkit sets `PS_RELEASE_WORKFLOW_SCRIPTED=1` as an explicit override is
`promote_release.py`'s `--direct` mode, defensively, before its post-squash-merge cleanup
step runs against the main checkout.

## Tests

```bash
python3 -m pytest tests/ -v
```

## Rollback branch protection

Branch protection on `main` is configured outside this toolkit. To remove it (e.g. to undo
the protection added when adopting the workflow):

```bash
gh api repos/<owner>/<repo>/branches/main/protection -X DELETE
```

## Gate concurrency

Gates (Gate 1 `precheck.sh` in `psrw ship` and `psrw sync-main`, Gate 2 `integration.sh` in `psrw promote`)
take a machine-wide slot (`lib/gate_lock.py`) so concurrent sessions do not starve each other of CPU and memory.
There are two pools. Every gate uses the **heavy** pool unless the repo's release branch declares
`"gate_weight": "light"` in `.release.json`: then Gate 1 uses the **light** pool and does not queue behind other
repos' heavy gates. Gate 2 and `psrw-gate-exec` are always heavy. `docs/lifecycle.md` says what qualifies as light.

A gate that cannot get a slot prints who holds it (pid, repo, feature, how long it has run), repeats that once
a minute, and retries every 5 s. When the timeout passes it exits 1 with
`ERROR: TimeoutError: no <weight> gate slot free ...`: the gate did not run, and a post-merge wait rolls the
merge back, and the timing log gets a `result: slot_timeout` line.

Nesting (`PSRW_GATE_HELD`, set by the engine; do not set it by hand). Only a **direct child process** of a slot's
holder shares that slot, as in `psrw-gate-exec a -- psrw-gate-exec b -- cmd`. Anything further down, such as
`psrw-gate-exec` called from a gate script, takes a slot of its own if one is free and otherwise exits at once
with an error: a command inside a slot never waits for another one, because that is how two gates deadlock. A
heavy request from a direct child of a light gate is an error:
a light slot never covers heavy work. The marker lists every slot a process sits in, outermost first
(`slot0.lock:<pid>,slot1.lock:<pid>`): taking or freeing a slot of its own never drops an inherited entry. A
process that holds more than one slot at once shares none of them with its children. Commands that take a repo lock (`psrw idea`, `refine`, `claim`, `unclaim`,
`epic open|fanout|verify|sync`, `gc --apply`, `sync`, `ship`, `sync-main`, `promote`) refuse to start anywhere inside a
slot: another command can hold that lock while it waits for the slot.

| Env var | Default | Meaning |
|---|---|---|
| `PSRW_GATE_SLOTS` | auto | Max **heavy** gates running at once on this machine. Unset: `1` while an iOS simulator is booted (`xcrun simctl list devices booted`) or the host is pressured, else `2`. A set value of `2`+ is also hard-clamped to `1` under pressure. On macOS, pressure is any of: `kern.memorystatus_vm_pressure_level` ≥ 4, `memory_pressure -Q` free < 20%, 1-minute load ≥ 2× CPU count; unreadable telemetry fails closed (`1`). On Linux it is 1-minute load ≥ 2× CPU count. Swap never clamps. The choice and the triggering signal print as `[gate-lock] N gate slot(s): ...` |
| `PSRW_GATE_LIGHT_SLOTS` | `2` | Max **light** gates running at once, on top of the heavy ones. Clamped to `1`, never `0`, while an iOS simulator is booted or the host is pressured. `0` turns the light pool off: light gates become heavy gates (heavy pool, heavy wait limit), as before the pool existed. A value that is not a whole number also turns it off, with a notice. Read when a `psrw` process starts, so it does not reach one that is already waiting |
| `PSRW_GATE_LOCK_TIMEOUT` | `600` light, `3600` heavy | Seconds to wait for a slot before giving up. A set value applies to both pools. Clamped to 0.1–14400; `nan`, `inf` and non-numbers are ignored with a notice. No wait is ever longer than 14400 s |
| `PSRW_GATE_TIMES` | `~/.cache/psrw/gate-times.jsonl` | Timing log: one JSON line per real Gate 1 / Gate 2 run (`repo`, `gate`, `feature`, `start`, `duration_s`, `result`, `weight`, and `wait_s`: seconds spent waiting for the slot), plus a `result: cache_hit` line (0.0s, left out of mean/max) per Gate 1 gate-cache hit and a `result: slot_timeout` line (0.0s, left out too; `wait_s` is how long it waited) per gate that gave up waiting for a slot. Read it with `psrw gate-times`. A write failure only warns |
| `PSRW_NO_SCCACHE` | unset | `1` stops Gate 1, Gate 2 and `psrw-gate-exec` from setting `RUSTC_WRAPPER=<sccache>` and `SCCACHE_DIR=/Volumes/MontM2/dev-cache/sccache`. They are set only when that volume is mounted, `sccache` is on PATH and `RUSTC_WRAPPER` is unset; a preset `SCCACHE_DIR` is kept |
| `PSRW_GATE_LOCK_DIR` | `~/.cache/psrw/gate-locks` | Where slot files live: `slot<N>.lock` (heavy) and `light<N>.lock` (light). The `flock` is the lock, and the kernel releases it if a gate dies. The JSON line inside (`pid`, `label`, `weight`, `acquired_at`, `repo`, `feature`, `gate`, `cmd`) only describes the holder to waiters. Keep the directory on a local disk, and never delete a slot file while gates run |
| `PSRW_MAX_WIP` | `3` | Features one repo may have claimed at once (precedence: `PSRW_MAX_WIP` env > `.release.json` `max_wip` > `3`). `psrw claim` refuses a new claim at the limit; `--resume` and `--reopen` are exempt. `0` disables |
