"""ps-release-workflow:ship — Gate 1 + merge feat/F-NNN into release/<v>.

D11/SR-1: the populated catalog lives ONLY in the _release worktree; MAIN's
catalog is []. So the catalog mutation/commit must target the _release worktree
in place — never the main checkout, and never copy main's catalog over it.
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from lib.backlog_paths import (
    NoReleaseInProgressError,
    get_backlog_catalog_path,
    get_release_worktree,
    read_release_state,
    release_worktree_path,
)
from lib.catalog import CatalogEntryNotFoundError, find_entry, mark_shipped, update_entry
from lib.epic import epic_children, epic_completeness, epic_folder_path, try_begin_verification
from lib.epic_gate import run_and_record
from lib.design_gate import check_design_artifacts, ui_files_changed
from lib import gate_cache
from lib.git_ops import GitError, _run as git_run, branch_exists, commit_paths, is_dirty
from lib import gate_times
from lib.sccache_env import apply_sccache_env
from lib.gate_lock import LIGHT_WARN_SECS, gate_slot, refuse_inside_slot, weight_for
from lib.hooks import HookPathError, resolve_hook
from lib.pnpm_guard import check_pnpm_policy
from lib.main_sync import (
    _BOOKKEEPING_DIRS, _BOOKKEEPING_FILE,
    MainSyncConflictError, missing_main_commits, resolve_main_ref, sync_main_into_release,
)
from lib.release_freeze import ReleaseFrozenError, frozen_error, frozen_since
from lib.release_integrity import check_feature_worktree_for_ship
from lib.reconcile import reconcile_claims, reconcile_duplicate_worktrees
from lib.repo import find_repo_root, is_ps_release_workflow_repo
from lib.shipped_unmerged import unmerged_commits, unmerged_warning
from lib.slug import slugify
from lib.state import file_lock, mutate_state
from lib.worktree_gc import (
    gc_lock_key, list_ignored_entries, list_running_processes_in, liveness_refusal, removable,
)


class DirtyTreeError(Exception): pass
class GateFailedError(Exception): pass
class NotInFeatureWorktreeError(Exception): pass
class FeatureNotReadyError(Exception): pass


def _run_precheck(tree: Path, *, gate_base: str | None = None, feature: str | None = None,
                  weight_tree: Path | None = None) -> int | None:
    """Run the Gate 1 script with cwd=tree; return its exit code.

    Gate 1 must resolve its script from the tree whose code it is verifying
    (audit A5) — the feature worktree pre-merge, the _release worktree
    post-merge — never the main checkout, whose script/code may differ. Mirrors
    promote's Gate 2, which resolves its script from the _release worktree. The
    path comes from that tree's .release.json hooks block, defaulting to
    scripts/precheck.sh. Returns None (with a loud stderr warning, not a hard
    error) when the tree has no such script — repos without one must keep
    working. Raises GateFailedError when the hooks value itself is unusable: an
    unrunnable gate must refuse, never silently skip. Callers that have already
    committed a merge MUST roll it back around that raise (see ship_current_work).
    `gate_weight` is read from `weight_tree` when given: ship passes the _release
    worktree there, so an unmerged feature cannot pick its own pool.
    """
    pnpm_violations = check_pnpm_policy(tree, base_ref=gate_base)
    if pnpm_violations:
        sample = "; ".join(pnpm_violations[:5])
        print(f"❌ Gate 1 REFUSED — pnpm-only policy violation: {sample}", file=sys.stderr)
        raise GateFailedError(f"pnpm-only policy violation: {sample}")
    try:
        precheck = resolve_hook(tree, "precheck")
    except HookPathError as e:
        print(f"❌ Gate 1 REFUSED — {e}", file=sys.stderr)
        raise GateFailedError(str(e))
    if not precheck.exists():
        print(f"⚠️ Gate 1 SKIPPED — {precheck} not found in {tree}", file=sys.stderr)
        return None
    def run() -> int:
        weight = weight_for(weight_tree or tree)
        repo_name = gate_times._repo_name(tree)
        who = feature or tree.name
        asked = time.monotonic()
        with gate_slot(f"gate1 {repo_name} {who}", weight=weight,
                       meta={"repo": repo_name, "feature": who, "gate": "gate1", "cmd": precheck.name},
                       on_timeout=lambda waited: gate_times.record_slot_timeout(
                           "gate1", tree, feature=feature, weight=weight, wait_s=waited)):
            wait_s = round(time.monotonic() - asked, 1)
            # Built inside the slot so the gate script inherits PSRW_GATE_HELD.
            env = {k: v for k, v in os.environ.items() if k != "PSRW_GATE_BASE"}
            if gate_base:
                env["PSRW_GATE_BASE"] = gate_base
            env = apply_sccache_env(env)
            extra = {"weight": weight, "wait_s": wait_s, "sha": gate_times.head_sha(tree),
                     "changed_files": gate_times.changed_files(tree, precheck, env=env, base=gate_base)}
            log = gate_times.gate_log_path(tree, "gate1")
            started = time.monotonic()
            rc = gate_times.timed(
                "gate1", tree, lambda: gate_times.run_teed([str(precheck)], cwd=tree, env=env, log=log),
                feature=feature, extra=extra, log_path=log)
            ran = time.monotonic() - started
            if weight == "light" and ran > LIGHT_WARN_SECS:
                print(f"⚠️ light Gate 1 ran {ran:.0f}s (over {LIGHT_WARN_SECS:.0f}s): it no longer fits the light "
                      f"pool. Set gate_weight to heavy or trim the gate", file=sys.stderr)
            return rc
    # Opt-in (.release.json gate_cache): skips the run on a recent PASS for this
    # exact tree. A no-op unless enabled — see lib/gate_cache.py for the risks.
    return gate_cache.run_cached(
        tree, precheck, run,
        on_cache_hit=lambda: gate_times.record_cache_hit("gate1", tree, feature=feature))


def _merge_tree_conflicts(rel_wt: Path, base: str, theirs: str) -> list[str]:
    """Paths `git merge-tree` reports conflicting when merging theirs into base.

    A ~30ms, side-effect-free probe so a doomed merge refuses BEFORE Gate 1
    burns minutes. Returns [] (proceed as before) when the merge is clean, or
    when a conflicting path carries any `merge` attribute on either side:
    merge-tree may not apply custom .gitattributes merge drivers, and falling
    through to today's real `git merge` is the safe direction. Raises
    GateFailedError when merge-tree itself fails (exit > 1).
    """
    mt = git_run(rel_wt, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                 base, theirs, check=False)
    if mt.returncode > 1:
        raise GateFailedError(f"merge-tree failed: {mt.stderr.strip()}")
    if mt.returncode == 0:
        return []
    # stdout (-z): the tree OID, then each conflicted path, NUL-separated, unquoted.
    paths = list(dict.fromkeys(p for p in mt.stdout.split("\0")[1:] if p))
    for src in (base, theirs):
        ca = git_run(rel_wt, "check-attr", "--source", src, "merge", "--", *paths, check=False)
        driven = [ln for ln in ca.stdout.splitlines() if not ln.endswith(": unspecified")]
        if ca.returncode != 0 or driven:
            print(f"⚠️  conflict precheck skipped for {theirs}: merge attribute on "
                  f"{', '.join(driven) or ca.stderr.strip()} — merge-tree may not honour "
                  f"custom merge drivers; falling through to the real merge", file=sys.stderr)
            return []
    return paths


def _find_marker(worktree: Path) -> dict:
    """Read .git/worktrees/<id>/working-feature.json for this worktree."""
    # Resolve the worktree's .git pointer.
    git_pointer = worktree / ".git"
    if git_pointer.is_file():
        # `gitdir: /path/to/.git/worktrees/<id>` format
        content = git_pointer.read_text().strip()
        gitdir = Path(content.split("gitdir:", 1)[1].strip())
        marker = gitdir / "working-feature.json"
        if marker.exists():
            return json.loads(marker.read_text())
    raise NotInFeatureWorktreeError(f"{worktree} has no working-feature.json marker")


def _log_removal(repo: Path, wt: Path, feature_id: str, source: str) -> None:
    """Record what a worktree held before it is removed. Never blocks the removal."""
    try:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "source": source,
            "feature": feature_id,
            "worktree": wt.name,
            "branch": git_run(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            "head_sha": git_run(wt, "rev-parse", "HEAD").stdout.strip(),
            "ignored_entries": list_ignored_entries(wt)[:50],
        }
        log = repo / ".claude" / "state" / "worktree-gc.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"⚠️  Could not write the worktree GC audit log for {wt.name}: {e}", file=sys.stderr)


def teardown_worktree(repo: Path, wt: Path, feature_id: str,
                      source: str = "ship_self") -> tuple[bool, str]:
    """Teardown a shipped feature worktree if all safety checks pass."""
    with file_lock(gc_lock_key(repo, wt)):
        ok, reason = removable(repo, wt, skip_liveness=True)
        if not ok:
            return False, reason
        try:
            own = Path.cwd().resolve().is_relative_to(Path(wt).resolve())
        except OSError:
            own = False
        live = liveness_refusal(wt, exclude_ancestors=own)
        if live:
            return False, live
        _log_removal(repo, Path(wt), feature_id, source)
        try:
            git_run(repo, "worktree", "remove", "--force", str(wt))
        except GitError as e:
            return False, str(e)
        claims_file = repo / ".claude" / "state" / "claims.json"
        def drop(claims: dict) -> dict:
            claims.pop(feature_id, None)
            return claims
        try:
            mutate_state(claims_file, drop, default={})
        except Exception as e:
            print(f"⚠️  Removed {wt.name} but could not drop claim {feature_id}: {e}", file=sys.stderr)
        return True, "removed"


def warn_surviving_processes(wt: Path) -> None:
    """Name the processes keeping a kept worktree busy (detached PPID=1 dev servers), so the
    session that started them can stop them before it closes."""
    try:
        own = Path.cwd().resolve().is_relative_to(Path(wt).resolve())
    except OSError:
        own = False
    try:
        procs = list_running_processes_in(wt, exclude_ancestors=own)
    except Exception as e:  # advisory only: must never fail a ship that already merged
        print(f"⚠️  Could not list processes in {wt} ({e}).", file=sys.stderr)
        return
    if procs is None:
        print(f"⚠️  Could not list processes in {wt} (lsof failed); check for leftover servers: "
              f"lsof -a -d cwd +D {wt}", file=sys.stderr)
    elif procs:
        names = ", ".join(f"{cmd or '?'} (pid={pid})" for pid, cmd in procs)
        print(f"⚠️  L1: processes still running in {wt.name}: {names}. "
              f"Stop them (kill <pid>) before closing this session.", file=sys.stderr)


def ship_current_work(
    worktree: Path,
    *,
    skip_readiness: bool = False,
    skip_design_gate: bool = False,
    no_sync_main: bool = False,
    teardown: bool = False,
    allow_backlog_only: bool = False,
) -> dict:
    """Gate 1, then merge this feature worktree into release/<v>.

    no_sync_main (CLI --no-sync-main) is the emergency bypass for the automatic
    absorption of main: the feature merges onto the release AS IS, so the tree
    Gate 1 verifies and the deploy runs may lack hotfixes on main. The result's
    "main_synced" is then None (vs 0 = up to date, N = commits absorbed).
    """
    worktree = Path(worktree).resolve()
    marker = _find_marker(worktree)
    feature_id = marker["feature"]

    if is_dirty(worktree):
        raise DirtyTreeError(f"{worktree} has uncommitted changes; commit or stash first")

    # Find repo root from the worktree's git common dir.
    common_dir = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"], cwd=worktree, capture_output=True, text=True, check=True
    ).stdout.strip()
    repo = Path(common_dir).parent.resolve()
    if not is_ps_release_workflow_repo(repo):
        raise RuntimeError(f"{repo} not opted into ps-release-workflow")

    # In-progress + version come from the _release worktree's .release.json
    # (fix #2 source of truth), not main — main carries only last-promoted state.
    state = read_release_state(repo)
    if state is None:
        # A finalized-but-uncleaned release (promote already opened its PR)
        # is frozen, not absent: say so, and where the feature should go.
        rj = release_worktree_path(repo) / ".release.json"
        if rj.exists():
            version = json.loads(rj.read_text()).get("version")
            if version:
                raise frozen_error(version, feature_id, "promoted: its PR is open or merged")
        raise NoReleaseInProgressError("No release in progress")
    release_version = state["version"]
    release_branch = f"release/{release_version}"

    # The _release worktree (release/<v>) — also enforces the in-progress guard.
    rel_wt = get_release_worktree(repo)

    # Wave 0 Readiness Defense-in-depth: Ensure spec is not an unrefined skeleton before shipping.
    enforce = state.get("enforce_readiness") or bool(state.get("quality_profile"))
    if enforce and not skip_readiness:
        refined_cat = get_backlog_catalog_path(repo, "refined")
        feat_entry = find_entry(refined_cat, feature_id)
        if feat_entry:
            from lib.readiness import check_spec_readiness
            feat_folder = rel_wt / ".claude" / "refined_backlog" / f"{feature_id}-{slugify(feat_entry['title'])}"
            spec_path = feat_folder / "spec.md"
            res = check_spec_readiness(spec_path)
            if not res.is_ready:
                raise FeatureNotReadyError(
                    f"Feature {feature_id} cannot be shipped: spec is not ready:\n"
                    + "\n".join(f"  - {r}" for r in res.reasons)
                )

    if skip_design_gate:
        print("⚠️ Design gate SKIPPED (--skip-design-gate)", file=sys.stderr)
    elif state.get("design_gate") is not False:
        feat_entry = find_entry(get_backlog_catalog_path(repo, "refined"), feature_id)
        if not feat_entry:
            print(f"⚠️ Design gate skipped: {feature_id} missing from catalog", file=sys.stderr)
        else:
            ui_files = ui_files_changed(worktree, release_branch)
            feature_dir = (worktree / ".claude" / "refined_backlog" /
                           f"{feature_id}-{slugify(feat_entry['title'])}")
            missing = check_design_artifacts(feature_dir, ui_files)
            if missing:
                raise FeatureNotReadyError(
                    f"Feature {feature_id} cannot be shipped: UI files changed: "
                    + ", ".join(ui_files[:10])
                    + (f" (and {len(ui_files) - 10} more)" if len(ui_files) > 10 else "")
                    + "\nMissing design artifacts: " + ", ".join(missing)
                    + "\nrun the impeccable skill (shape -> design-brief.md, critique -> critique.md) "
                      "or pass --skip-design-gate with a reason"
                )

    feat_branch = f"feat/{feature_id}"
    # Fetch outside the lock (network); the merge itself happens under it.
    # --no-sync-main skips the fetch too: the bypass exists for when main (or
    # origin) must not be consulted at all.
    main_ref = None if no_sync_main else resolve_main_ref(repo)
    # (re-resolved after Gate 1 below so a hotfix landing mid-gate is absorbed)

    # Conflict precheck: refuse a merge that cannot succeed before Gate 1 runs.
    # Read outside the lock, so pairwise vs. this HEAD only — a ship landing
    # meanwhile (or a main+feature 3-way conflict) is still caught at merge time.
    if not branch_exists(rel_wt, feat_branch):
        raise GateFailedError(f"{feat_branch} does not exist (nothing run, nothing merged)")
    base = git_run(rel_wt, "rev-parse", "HEAD").stdout.strip()
    for theirs in filter(None, [main_ref, feat_branch]):
        conflicts = _merge_tree_conflicts(rel_wt, base, theirs)
        if theirs == main_ref and any(
                p == _BOOKKEEPING_FILE or p.startswith(_BOOKKEEPING_DIRS) for p in conflicts):
            conflicts = []  # sync_main_into_release has the specific bookkeeping refusal
        if not conflicts:
            continue
        msg = (f"{theirs} conflicts with {release_branch}: {', '.join(conflicts)} "
               f"(nothing run, nothing merged)")
        if theirs == main_ref:
            raise MainSyncConflictError(
                f"{msg}.\nResolve by hand: cd {rel_wt} && git merge {main_ref}   "
                f"# resolve, commit, then re-run the psrw command")
        raise GateFailedError(msg)

    # Feature already catalogued shipped (a re-ship): warn, never block, if its
    # branch still carries commits the release lacks (the F-138 failure mode).
    prior = find_entry(get_backlog_catalog_path(repo, "refined"), feature_id)
    if prior and prior.get("status") == "shipped":
        n = unmerged_commits(rel_wt, release_version, feature_id)
        if n:
            print(f"⚠️ {unmerged_warning(feature_id, release_version, n)}", file=sys.stderr)

    # Release integrity: refuse a detached/wrong-branch worktree or an empty /
    # bookkeeping-only diff before Gate 1, so no ship silently drops commits.
    integrity = check_feature_worktree_for_ship(
        worktree, rel_wt, feature_id, release_branch,
        prior_status=(prior or {}).get("status"),
        prior_shipped_sha=(prior or {}).get("shipped_sha"),
        allow_backlog_only=allow_backlog_only)
    if not integrity.ok:
        raise GateFailedError(f"{integrity.message} (nothing run, nothing merged)")
    guarded_tip = integrity.details["branch_tip"]

    # Run Gate 1 from the FEATURE worktree — it verifies the code being shipped
    # (audit A5: resolving from `repo` ran the main checkout's precheck against
    # the main checkout's code). Missing precheck warns loudly but allows.
    pre_tree_sha = git_run(worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
    rc = _run_precheck(worktree, feature=feature_id, weight_tree=rel_wt)
    if rc is not None and rc != 0:
        raise GateFailedError(f"Gate 1 (scripts/precheck.sh) failed in {worktree}")
    post_tree_sha = git_run(worktree, "rev-parse", "HEAD^{tree}").stdout.strip()
    feature_tree_sha = pre_tree_sha if (rc == 0 and post_tree_sha == pre_tree_sha) else None

    # Merge feat/<feature_id> into release/<v> in the _release worktree.
    # Serialize the whole merge → re-verify → rollback → mark critical section on
    # the shared _release worktree so two concurrent ships can't corrupt the tree
    # or roll back the wrong commit.
    # Re-fetch: a hotfix merged to main during Gate 1 must still be absorbed.
    main_ref = None if no_sync_main else resolve_main_ref(repo)
    with file_lock(rel_wt):
        # Checked under the lock promote freezes under: a ship either lands
        # before promote starts (and is in the PR) or is refused here.
        since = frozen_since(repo, release_version)
        if since:
            raise frozen_error(release_version, feature_id, f"promote started at {since}")
        shipped_sha = git_run(rel_wt, "rev-parse", feat_branch).stdout.strip()
        wt_head_sha = git_run(worktree, "rev-parse", "HEAD").stdout.strip()
        if not (wt_head_sha == shipped_sha == guarded_tip):
            raise GateFailedError(
                f"{feat_branch} moved during Gate 1 (checked {guarded_tip[:12]}, branch now "
                f"{shipped_sha[:12]}, worktree HEAD {wt_head_sha[:12]}) — nothing merged; re-run ship")
        # Every rollback below resets to the pre-ship head: after a main sync
        # plus the feature merge, HEAD~1 would leave the untested sync standing.
        pre_sha = git_run(rel_wt, "rev-parse", "HEAD").stdout.strip()
        # A hotfix merged to main while this release is open must be in the
        # release BEFORE the feature lands, so Gate 1 and the local deploy see
        # release + hotfix + feature. A conflict refuses the whole ship loudly,
        # release untouched (sync_main_into_release aborts its own merge).
        main_synced = None
        if main_ref is not None:
            main_synced = sync_main_into_release(repo, rel_wt, release_branch, main_ref)
        # A ship or sync that landed during Gate 1 may already carry this tip's
        # commits; then the merge below is a silent no-op. Re-check against now.
        integrity = check_feature_worktree_for_ship(
            worktree, rel_wt, feature_id, release_branch,
            prior_status=(prior or {}).get("status"),
            prior_shipped_sha=(prior or {}).get("shipped_sha"),
            allow_backlog_only=allow_backlog_only)
        if not integrity.ok:
            git_run(rel_wt, "reset", "--hard", pre_sha)
            raise GateFailedError(f"{integrity.message} (re-checked before the merge; "
                                  f"release/{release_version} reset to {pre_sha[:12]})")
        try:
            git_run(rel_wt, "merge", "--no-ff", "-m", f"merge {feat_branch} into {release_branch}", feat_branch)
        except GitError as e:
            # Abort any partial/conflicted merge before surfacing the failure.
            git_run(rel_wt, "merge", "--abort", check=False)
            git_run(rel_wt, "reset", "--hard", pre_sha)
            raise GateFailedError(f"merge of {feat_branch} into {release_branch} failed: {e}")

        # Re-verify Gate 1 on the MERGED result — unless the merge produced the
        # exact same tree SHA already verified in the feature worktree (e.g. a
        # clean fast-forward merge with zero extra commits) and the caller did
        # not force double-gating via PSRW_ALWAYS_DOUBLE_GATE=1.
        merged_tree_sha = git_run(rel_wt, "rev-parse", "HEAD^{tree}").stdout.strip()
        always_double = os.environ.get("PSRW_ALWAYS_DOUBLE_GATE", "").strip().lower() in ("1", "true", "yes")
        if (
            not always_double
            and feature_tree_sha is not None
            and merged_tree_sha == feature_tree_sha
        ):
            print(
                f"⏭️  Gate 1 post-merge skipped — merged tree {merged_tree_sha[:12]} "
                f"matches verified feature tree (set PSRW_ALWAYS_DOUBLE_GATE=1 to force)"
            )
            rc = 0
        else:
            try:
                rc = _run_precheck(rel_wt, gate_base=pre_sha, feature=f"{feature_id} post-merge")
            except BaseException:
                # Any failure (bad hooks.precheck path, gate-slot timeout, Ctrl-C) must not
                # leave the merge standing: the
                # raise would otherwise skip the rollback below and escape the lock
                # with the feature merged on release/<v> while ship reports failure.
                git_run(rel_wt, "reset", "--hard", pre_sha)
                raise
        if rc is not None and rc != 0:
            # Roll back the merge (and any main sync): back to the pre-ship head.
            git_run(rel_wt, "reset", "--hard", pre_sha)
            msg = "Gate 1 failed on combined release after merge — rolled back"
            if main_synced:
                msg += (f" to {pre_sha[:12]} (undid the feature merge AND the sync of "
                        f"{main_synced} commit(s) from {main_ref}; run psrw sync-main to "
                        f"test the sync on its own)")
            raise GateFailedError(msg)

        # Mark catalog status=shipped IN PLACE in the _release worktree (D11/SR-1).
        # The populated catalog lives only here; main's is []. No copy step.
        # Raises CatalogEntryNotFoundError if the marker's feature id drifted out
        # of the catalog (audit A6) — surfaced as a clean CLI error in main().
        # Returns False when already shipped on this version (re-ship): no
        # rewrite. Commit the catalog whenever it is dirty (M-2): a previous run
        # that crashed between mark_shipped and the commit left the change
        # uncommitted — "no change now" must not strand it forever.
        refined_cat = get_backlog_catalog_path(repo, "refined")
        # shipped_sha is the exact feature commit merged, so cleanup can prove
        # it reached main (a feature branch may move on after the ship).
        def record_sha(e: dict) -> None:
            e["shipped_sha"] = shipped_sha
        mark_shipped(refined_cat, feature_id, release_version)
        update_entry(refined_cat, feature_id, record_sha)
        # epic_cat too: an unclaim or verify that crashed before its commit must not
        # be wiped by the next Gate-1 rollback.
        commit_paths(rel_wt, f"chore(catalog): {feature_id} status=shipped on {release_version}",
                     [refined_cat, get_backlog_catalog_path(repo, "epic")])

        # G-E2 CAS: decide, under this same lock (HEAD is stable here), whether
        # THIS ship is the one that triggers the epic outcome check. The check
        # itself must not run inside this lock — see below, outside the `with`.
        epic_id = (find_entry(refined_cat, feature_id) or {}).get("epic")
        cas_sha = None
        idea_cat = get_backlog_catalog_path(repo, "idea")
        epic_cat = get_backlog_catalog_path(repo, "epic")
        if epic_id:
            complete, _ = epic_completeness(idea_cat, refined_cat, epic_id, release_version)
            if complete:
                head = git_run(rel_wt, "rev-parse", "HEAD").stdout.strip()
                if try_begin_verification(epic_cat, epic_id, head):
                    cas_sha = head
                    # Commit the CAS win NOW, still inside the lock. try_begin_
                    # verification's write is a plain, uncommitted filesystem
                    # change (mutate_state does tmp-write + replace, no git);
                    # left uncommitted, a concurrent ship's Gate-1 rollback
                    # (`git reset --hard <pre-ship head>`, above) wipes it and reverts
                    # the epic to "open" while this run's multi-minute check
                    # is still in flight — the exact double-run the CAS exists
                    # to prevent (finding 1/7).
                    commit_paths(rel_wt, f"chore(epic): {epic_id} verification claimed at {head}",
                                 [epic_cat])

    # Lock released; only the CAS winner reaches here. The check can take
    # minutes, so holding the _release lock across it would stall every
    # concurrent ship — only the catalog write recording its outcome
    # (lib.epic_gate.run_and_record) is serialized, under its own short lock.
    epic_outcome = None
    if cas_sha:
        # promoted_to is None until an idea is promoted to refined (finding
        # 5/13) — filter it out exactly like epic.py's epic_verify does, so a
        # concurrent `epic fanout` landing between the lock release above and
        # this read can't crash `",".join(sorted(features))` on a mixed
        # str/None list downstream in run_epic_check.
        features = [i["promoted_to"] for i in epic_children(idea_cat, epic_id)
                    if i.get("promoted_to")]
        epic_dir = epic_folder_path(repo, epic_id)
        rc, _entry = run_and_record(repo, rel_wt, epic_cat, epic_id, features, cas_sha,
                                     epic_dir, release_version)
        epic_outcome = {"epic": epic_id, "rc": rc, "sha": cas_sha}

    reconcile_claims(repo, refined_cat, force_prune={feature_id})
    reconcile_duplicate_worktrees(
        repo,
        refined_cat,
        active_worktree=worktree,
        current_owner=marker.get("owner"),
    )

    teardown_status = None
    if teardown:
        teardown_ok, teardown_reason = teardown_worktree(repo, worktree, feature_id)
        teardown_status = {"ok": teardown_ok, "reason": teardown_reason}

    return {"ok": True, "feature": feature_id, "release": release_version,
            "rel_wt": str(rel_wt), "epic_outcome": epic_outcome,
            "main_synced": main_synced, "teardown": teardown_status}


def main() -> int:
    import argparse
    p = argparse.ArgumentParser(
        prog="psrw ship",
        description="Run Gate 1 (precheck.sh), then merge this feature worktree "
                    "into release/<v>.",
    )
    g = p.add_mutually_exclusive_group()
    g.add_argument("--deploy", action="store_true",
                   help="force the post-merge local deploy")
    g.add_argument("--no-deploy", action="store_true",
                   help="skip the post-merge local deploy (use when other sessions "
                        "are shipping to the same release right now — batch the "
                        "deploy once after the burst instead of racing rebuilds)")
    p.add_argument("--skip-readiness", action="store_true",
                   help="skip spec readiness check (for legacy migrations only)")
    p.add_argument("--skip-design-gate", action="store_true",
                   help="skip the design gate (provide a reason)")
    p.add_argument("--no-sync-main", action="store_true", dest="no_sync_main",
                   help="EMERGENCY BYPASS: do not absorb main (hotfixes) into release/<v> "
                        "before merging; the release may then lag main until psrw sync-main")
    p.add_argument("--no-gate-cache", action="store_true", dest="no_gate_cache",
                   help="force a real Gate 1 run even if the opt-in gate_cache has a "
                        "recent PASS for this tree (same as PSRW_GATE_CACHE=off)")
    p.add_argument("--allow-backlog-only", action="store_true", dest="allow_backlog_only",
                   help="ship a feature whose diff touches only psrw bookkeeping "
                        "(.release.json, .claude/*_backlog/, .claude/state/)")
    p.add_argument("--keep-worktree", action="store_true",
                   help="keep feature worktree after shipping (do not tear down)")
    p.add_argument("--sweep-siblings", action="store_true",
                   help="also remove other shipped worktrees that are idle and removable "
                        "(off by default)")
    p.add_argument("--no-sweep-siblings", action="store_true",
                   help="never sweep sibling worktrees, even with --sweep-siblings "
                        "(same as PSRW_NO_SIBLING_SWEEP=1)")
    args = p.parse_args()
    if refuse_inside_slot("ship"):
        return 1
    if args.no_gate_cache:
        os.environ["PSRW_GATE_CACHE"] = "off"

    cwd = Path.cwd()
    try:
        result = ship_current_work(cwd, skip_readiness=args.skip_readiness,
                                   skip_design_gate=args.skip_design_gate,
                                   no_sync_main=args.no_sync_main,
                                   allow_backlog_only=args.allow_backlog_only)
    except (DirtyTreeError, GateFailedError, NotInFeatureWorktreeError,
            NoReleaseInProgressError, CatalogEntryNotFoundError, GitError,
            FeatureNotReadyError, MainSyncConflictError, ReleaseFrozenError,
            RuntimeError, TimeoutError) as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    print(f"\n✅ Shipped {result['feature']} to release/{result['release']}")
    if result.get("main_synced"):
        print(f"   Synced {result['main_synced']} commit(s) from main into "
              f"release/{result['release']} first (hotfixes).")
    elif args.no_sync_main:
        print(f"\n⚠️  Main sync SKIPPED (--no-sync-main): release/{result['release']} may "
              f"lack hotfixes on main. Absorb them with: psrw sync-main", file=sys.stderr)
    # The epic outcome check is separate from Gate 1 (finding 12): ship must
    # never go silently green when it ran and failed — an operator reading
    # only the checkmark below would not learn about it until G-E3 blocks
    # promote, minutes or a release cycle later.
    epic_outcome = result.get("epic_outcome")
    if epic_outcome is not None and epic_outcome["rc"] not in (None, 0):
        print(
            f"\n⚠️  Epic {epic_outcome['epic']} outcome check FAILED (exit "
            f"{epic_outcome['rc']}) at {epic_outcome['sha'][:12]} — recorded as "
            f"failed_verification. The merge above still stands; fix the epic "
            f"before promote, or re-check with "
            f"`psrw epic verify --force {epic_outcome['epic']}`.",
            file=sys.stderr,
        )

    rel_wt = Path(result["rel_wt"])
    # Resolve through the hooks block exactly as promote does — a hardcoded
    # rel_wt/"scripts"/"deploy-local.sh" made a repo with a custom
    # hooks.deploy_local get a deploy from promote and a silent no-op from ship
    # (the .exists() gate just failed), while ship/SKILL.md already advertised
    # "the repo's own local deploy script (default scripts/deploy-local.sh)".
    try:
        deploy_script = resolve_hook(rel_wt, "deploy_local")
    except HookPathError as e:
        # We are PAST the merge: ship_current_work() has already merged and
        # marked the catalog. Refuse the deploy LOUDLY (an unrunnable configured
        # hook must never be silently skipped) but do NOT imply the ship failed —
        # and keep the exit code 0, matching the existing precedent below where a
        # deploy script that runs and FAILS also leaves ship successful.
        print(
            f"\n❌ Post-merge local deploy REFUSED — {e}\n"
            f"   The merge into release/{result['release']} SUCCEEDED and the catalog "
            f"is marked shipped; only the deploy was skipped.\n"
            f"   Fix hooks.deploy_local in .release.json on release/{result['release']}, "
            f"then deploy by hand: cd {rel_wt} && ./scripts/deploy-local.sh",
            file=sys.stderr,
        )
        print(f"\n   Continue with next feature, or promote: psrw promote")
        return 0
    # Never deploy a release that is missing commits on main: a hotfix that
    # landed after the merge above would vanish from the local cluster.
    # --no-sync-main opted out of consulting main altogether (and was warned
    # above), so the refusal is skipped along with the sync.
    behind = [] if args.no_sync_main else missing_main_commits(rel_wt, resolve_main_ref(rel_wt))
    if behind and not args.no_deploy:
        print(
            f"\n❌ Post-merge local deploy REFUSED — release/{result['release']} is "
            f"{len(behind)} commit(s) behind main (a hotfix landed after this ship's "
            f"sync).\n   The merge SUCCEEDED; only the deploy was skipped. Sync and "
            f"deploy: psrw sync-main --deploy",
            file=sys.stderr,
        )
    elif args.no_deploy:
        # An explicit choice — reported as such, never as "not configured".
        hint = (f" Run it manually when ready: cd {rel_wt} && {deploy_script}"
                if deploy_script.exists() else "")
        print(f"\n⏭️  Local deploy skipped (--no-deploy).{hint}")
    elif not deploy_script.exists():
        # Never skip silently: a repo without a deploy script otherwise leaves
        # the local cluster on stale code with no hint that nothing deployed.
        print(f"\nℹ️  Local deploy skipped: no local deploy configured: add "
              f"scripts/deploy-local.sh or hooks.deploy_local "
              f"(looked for {deploy_script}).")
    else:
        # Deploy-local is a DEFAULT step of ship (treat merge-to-release like an
        # MR merge that triggers a staging deploy). Precedence (--no-deploy is
        # handled above, before the existence check):
        #   --deploy         -> force deploy
        #   interactive tty  -> prompt (Enter = yes)
        #   non-interactive  -> deploy by default
        # deploy-local.sh itself refuses any non-local kubectl context, so this
        # can never touch prod even when it runs unattended.
        if args.deploy:                         # was: "--deploy" in sys.argv
            deploy_now = True
        elif sys.stdin.isatty():
            deploy_now = False
            try:
                choice = input("\nDeploy the release locally now? [Y/n]: ").strip().lower()
                if choice in ('', 'y', 'yes'):
                    deploy_now = True
            except KeyboardInterrupt:
                pass
        else:
            deploy_now = True

        if deploy_now:
            print("\n🚀 Running local deployment...")
            rc = subprocess.run([str(deploy_script)], cwd=rel_wt).returncode
            if rc != 0:
                print(f"\n⚠️  {deploy_script.name} exited {rc} — verify pods (it can be "
                      f"a false negative on a stale image/migrate). Re-run: "
                      f"cd {rel_wt} && {deploy_script}")
        else:
            print(f"\n⏭️  Local deploy skipped. Run it manually when ready: "
                  f"cd {rel_wt} && {deploy_script}")

    if not args.keep_worktree:
        repo = find_repo_root(cwd)
        ok, reason = teardown_worktree(repo, cwd, result["feature"])
        if ok:
            print(f"\n🧹 Worktree {cwd.name} removed.")
            print(f"👉 Change directory: cd {rel_wt}")
        else:
            print(f"\nℹ️  Worktree {cwd.name} kept: {reason}")
            warn_surviving_processes(cwd)
        no_sweep = (args.no_sweep_siblings
                    or os.environ.get("PSRW_NO_SIBLING_SWEEP", "").strip().lower() in ("1", "true", "yes"))
        wt_root = repo / ".claude" / "worktrees"
        if args.sweep_siblings and not no_sweep and wt_root.is_dir():
            for other_wt in sorted(wt_root.iterdir()):
                if not other_wt.is_dir() or other_wt.name == "_release" or other_wt.resolve() == cwd.resolve():
                    continue
                ok_other, _ = removable(repo, other_wt, idle_window_hours=1.0, skip_liveness=False)
                if ok_other:
                    try:
                        m = _find_marker(other_wt)
                        fid_other = m.get("feature", "")
                    except Exception:
                        fid_other = ""
                    ok_rm, _ = teardown_worktree(repo, other_wt, fid_other, source="ship_sibling_sweep")
                    if ok_rm:
                        print(f"🧹 Swept previously-shipped worktree: {other_wt.name}")
    else:
        print(f"\nℹ️  Worktree {cwd.name} kept (--keep-worktree).")
        warn_surviving_processes(cwd)

    print(f"\n   Continue with next feature, or promote: psrw promote")
    return 0


if __name__ == "__main__":
    sys.exit(main())
