"""ps-release-workflow:claim — atomically claim F-NNN + cut a feature worktree (D11/SR-1/D12).

Atomicity: the host-local claim ledger (.claude/state/claims.json) lives in the MAIN
checkout and is gitignored — the flock-guarded try_claim runs there. The refined-backlog
catalog read (for --next / lookup) AND the status=claimed mutation + commit all happen on
the long-lived `_release` worktree (release/<v>), never the main checkout (SR-1). Refuses
before any feature lookup if no release is in progress (D12).
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from lib.backlog_paths import (
    NoReleaseInProgressError,
    get_backlog_catalog_path,
    get_release_worktree,
    read_release_state,
)
from lib.catalog import CatalogEntryNotFoundError, find_entry, list_entries, update_entry
from lib.git_ops import (
    GitError,
    _run as git_run,
    add_worktree,
    add_worktree_new_branch,
    branch_exists,
    commit_paths,
    delete_branch_local,
    is_dirty,
    remove_worktree,
)
from lib.owner import current_session_id, resolve_owner_id
from lib.reconcile import reconcile_claims, reconcile_duplicate_worktrees
from lib.repo import find_repo_root, is_ps_release_workflow_repo
from lib.slug import slugify
from lib.gate_lock import refuse_inside_slot
from lib.state import file_lock, mutate_state


class AlreadyClaimedError(Exception): pass
class NoFreeFeatureError(Exception): pass
class FeatureNotFoundError(Exception): pass
class NotClaimedError(Exception): pass


class FeatureNotReadyError(Exception): pass
class WipLimitError(Exception): pass


DEFAULT_MAX_WIP = 3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_repo_max_wip(repo: Optional[Path]) -> Optional[int]:
    """Optional per-repo `max_wip` in `.release.json` (`_release` first, then main)."""
    if repo is None:
        return None
    candidates: list[dict] = []
    try:
        rel_state = read_release_state(repo)
        if isinstance(rel_state, dict):
            candidates.append(rel_state)
    except (OSError, ValueError):
        pass
    try:
        main_rj = json.loads((Path(repo) / ".release.json").read_text())
        if isinstance(main_rj, dict):
            candidates.append(main_rj)
    except (OSError, ValueError):
        pass
    for data in candidates:
        if "max_wip" in data:
            val = data["max_wip"]
            if isinstance(val, int) and not isinstance(val, bool):
                return val
            return None
    return None


def _max_wip(repo: Optional[Path] = None) -> int:
    """Claims allowed per repo. Precedence: PSRW_MAX_WIP env > .release.json max_wip > DEFAULT_MAX_WIP.
    <= 0 disables; junk/invalid falls through to the next lower source (or DEFAULT_MAX_WIP).
    """
    env_raw = os.environ.get("PSRW_MAX_WIP")
    if env_raw is not None:
        try:
            return int(env_raw)
        except ValueError:
            pass
    repo_val = _read_repo_max_wip(repo)
    if repo_val is not None:
        return repo_val
    return DEFAULT_MAX_WIP


def _active_features(claims: dict, catalog: list) -> set:
    """Features in flight: catalog `claimed`, plus ledger rows of `open` features.

    A concurrent claim writes its ledger row before the catalog says `claimed`.
    Rows for shipped/promoted features are stale and do not count.
    """
    status = {e["id"]: e.get("status") for e in catalog}
    return {fid for fid, s in status.items() if s == "claimed"} | {
        fid for fid in claims if status.get(fid) == "open"
    }


def _drop_claim(claims_file: Path, feature_id: str) -> None:
    """Remove the claims.json entry for `feature_id` (under the ledger flock)."""
    def drop(claims: dict) -> dict:
        claims.pop(feature_id, None)
        return claims
    mutate_state(claims_file, drop, default={})


def release_ahead(repo: Path, branch: str) -> int:
    """Commits on release/<v> that `branch` lacks (0 when unknown — never raises).

    A fresh feature branch is cut from main, so its own spec/plan (committed on
    release/<v>) are missing until `psrw sync` merges the release in.
    """
    try:
        state = read_release_state(repo)
        if state is None or not state.get("version"):
            return 0
        # Local release branch only: the _release worktree always has it checked out.
        res = git_run(
            repo, "rev-list", "--count",
            f"refs/heads/{branch}..refs/heads/release/{state['version']}", check=False,
        )
        return int(res.stdout.strip()) if res.returncode == 0 else 0
    except (OSError, ValueError, GitError):
        return 0


def _next_steps(worktree: Path, folder: str, ahead: int) -> dict:
    """Machine-readable follow-up fields shared by claim and resume.

    `ahead` must be counted BEFORE the claim/resume catalog commit lands on
    release/<v>, or that bookkeeping commit alone would read as "needs sync".
    """
    needs_sync = ahead > 0
    nxt = (["psrw sync"] if needs_sync else []) + ["/subagent-driven-development"]
    return {
        "plan": str(worktree / ".claude" / "refined_backlog" / folder / "plan.md"),
        "needs_sync": needs_sync,
        "release_ahead": ahead,
        "next": nxt,
    }


def claim_feature(
    repo: Path, feature_id: Optional[str], *, owner: str, select_next: bool = False,
    skip_readiness: bool = False, reopen: bool = False
) -> dict:
    repo = Path(repo)
    if not is_ps_release_workflow_repo(repo):
        raise RuntimeError(f"{repo} not opted into ps-release-workflow")

    # Release-in-progress check FIRST — before any feature lookup (D12).
    # Raises NoReleaseInProgressError if .release.json not in_progress or _release missing.
    wt = get_release_worktree(repo)

    # Catalog reads + the status mutation/commit all target the _release worktree (SR-1).
    refined_cat = get_backlog_catalog_path(repo, "refined")
    # The claim ledger stays in the MAIN checkout (gitignored, host-local).
    claims_file = repo / ".claude" / "state" / "claims.json"
    reconcile_claims(repo, refined_cat)

    if select_next:
        if reopen:
            raise ValueError("--reopen and --next are mutually exclusive")
        feature_id = None
        for e in list_entries(refined_cat):
            if e.get("status") == "open":
                feature_id = e["id"]
                break
        if not feature_id:
            raise NoFreeFeatureError("no unclaimed open features in refined_backlog")

    if feature_id is None:
        raise ValueError("must pass feature_id or select_next=True")

    feat = find_entry(refined_cat, feature_id)
    if feat is None:
        raise FeatureNotFoundError(feature_id)

    status = feat.get("status")
    if status == "shipped" and not reopen:
        raise RuntimeError(
            f"Feature {feature_id} has already shipped on release {feat.get('release_version')}. "
            f"If you need to inspect or fix it before release promote, run `psrw claim --reopen {feature_id}`."
        )
    if status == "promoted":
        raise RuntimeError(
            f"Feature {feature_id} has already been promoted to main. "
            f"Reopen is only permitted for features shipped in the current active release."
        )
    if reopen and status != "shipped":
        raise RuntimeError(
            f"Feature {feature_id} has status '{status}', not 'shipped'. "
            f"--reopen is only permitted for shipped features."
        )

    # Wave 0 Readiness Enforcement: Feature spec must not be an unrefined skeleton
    # Enforced when repo opts into quality_profile (e.g. web-ui) or enforce_readiness=True,
    # unless skip_readiness is explicitly passed.
    state = read_release_state(repo) or {}
    enforce = state.get("enforce_readiness") or bool(state.get("quality_profile"))
    if enforce and not skip_readiness and not reopen:
        from lib.readiness import check_spec_readiness
        feat_folder = wt / ".claude" / "refined_backlog" / f"{feature_id}-{slugify(feat['title'])}"
        spec_path = feat_folder / "spec.md"
        res = check_spec_readiness(spec_path)
        if not res.is_ready:
            raise FeatureNotReadyError(
                f"Feature {feature_id} is not ready to be claimed:\n" + "\n".join(f"  - {r}" for r in res.reasons)
            )

    slug = slugify(feat["title"])
    worktree_path = repo / ".claude" / "worktrees" / f"{feature_id}-{slug}"
    branch_name = f"feat/{feature_id}"

    # Atomic claim attempt — flock around claims.json (in the main checkout).
    def try_claim(claims: dict) -> dict:
        if feature_id in claims and not reopen:
            raise AlreadyClaimedError(
                f"{feature_id} held by owner={claims[feature_id]['owner']}"
            )
        max_wip = _max_wip(repo)
        if max_wip > 0 and not reopen:
            active = _active_features(claims, list_entries(refined_cat)) - {feature_id}
            if len(active) >= max_wip:
                raise WipLimitError(
                    f"{len(active)} features already claimed (limit {max_wip}): "
                    f"{', '.join(sorted(active))} — ship or unclaim one first"
                )
        claims[feature_id] = {
            "owner": owner,
            "worktree": str(worktree_path),
            "claimed_at": _now(),
            # Distinguishes local sessions that share one owner id (unclaim warns
            # when a different session abandons this claim).
            "session_id": current_session_id(),
        }
        if reopen:
            claims[feature_id]["reopened"] = True
        return claims

    mutate_state(claims_file, try_claim, default={})

    # Transactional claim (audit A4): everything after the ledger entry must
    # either complete or roll the entry back — a failed claim leaves no
    # half-state (no orphaned ledger row, no dangling worktree/branch, no
    # ledger/catalog drift). The catalog mutate+commit step is INSIDE this
    # rollback too (M-1): a failure there tears everything down before
    # re-raising, so the feature never gets wedged half-claimed.
    created_worktree = False
    created_branch = False
    reattached = False
    try:
        reconcile_duplicate_worktrees(
            repo,
            refined_cat,
            planned_worktree=(feature_id, worktree_path),
            current_owner=owner,
        )
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        if worktree_path.is_dir():
            reattached = True
        elif branch_exists(repo, branch_name):
            # Re-attach (B-1): the branch survives an unclaim (branches are
            # always kept), so attach a fresh worktree to it — prior commits
            # stay intact — instead of dying on "branch already exists".
            add_worktree(repo, worktree_path, branch_name)
            reattached = True
            created_worktree = True
        else:
            # Cut feat/<F-NNN> off shipped_sha (if reopening) or main.
            base_ref = feat.get("shipped_sha") or "main"
            add_worktree_new_branch(repo, worktree_path, branch_name, base_ref)
            created_branch = True
            created_worktree = True

        # Write working-feature.json marker into .git/worktrees/<id>-<slug>/.
        wt_meta = repo / ".git" / "worktrees" / f"{feature_id}-{slug}"
        marker_data = {
            "feature": feature_id,
            "owner": owner,
            "claimed_at": _now(),
            "session_id": current_session_id(),
        }
        if reopen:
            marker_data["reopened"] = True

        if wt_meta.exists():
            (wt_meta / "working-feature.json").write_text(json.dumps(marker_data, indent=2))
        elif (worktree_path / ".git").is_dir():
            (worktree_path / ".git" / "working-feature.json").write_text(json.dumps(marker_data, indent=2))

        # --reopen bases on shipped_sha by design; never ask it to sync.
        ahead = 0 if reopen else release_ahead(repo, branch_name)

        # SR-1: mark catalog status=claimed in the _release worktree and commit
        # THERE. If reopening an already-shipped feature, status remains "shipped".
        if not reopen:
            def mark_claimed(e: dict) -> None:
                e["status"] = "claimed"
                e["claimed_by"] = owner
                e["claimed_at"] = _now()

            with file_lock(wt):
                update_entry(refined_cat, feature_id, mark_claimed)
                commit_paths(wt, f"chore(catalog): claim {feature_id}",
                             [refined_cat, get_backlog_catalog_path(repo, "epic")])
    except BaseException:
        if created_worktree:
            # Best-effort: tear down what this claim created so a retry is clean.
            try:
                remove_worktree(repo, worktree_path, force=True)
            except GitError:
                pass
        if created_branch:
            # Only delete a branch the claim itself created — a re-attached
            # pre-existing branch carries prior work and must survive (B-1).
            try:
                delete_branch_local(repo, branch_name, force=True)
            except GitError:
                pass
        _drop_claim(claims_file, feature_id)
        raise

    if reattached and not reopen:
        print(
            f"ℹ️  re-attached to existing branch {branch_name} (has prior commits "
            f"from a previous claim — review before building on top)",
            file=sys.stderr,
        )

    return {
        "feature": feature_id,
        "worktree": str(worktree_path),
        "branch": branch_name,
        "owner": owner,
        "reattached": reattached,
        "reopened": reopen,
        **_next_steps(worktree_path, f"{feature_id}-{slug}", ahead),
    }


def resume_feature(repo: Path, feature_id: str, *, owner: str) -> dict:
    """Re-own (or recreate) the worktree of a feature already `claimed` in the catalog.

    Heals the observed drift (audit B2): features stuck `claimed` whose worktrees
    were deleted out-of-band, some missing from claims.json entirely (owner only
    in the catalog's claimed_by). Never goes through the AlreadyClaimedError path
    — `claimed` status is the precondition here, not a conflict.
    """
    repo = Path(repo)
    if not is_ps_release_workflow_repo(repo):
        raise RuntimeError(f"{repo} not opted into ps-release-workflow")

    # Release-in-progress check FIRST, same as claim (D12).
    wt = get_release_worktree(repo)
    refined_cat = get_backlog_catalog_path(repo, "refined")
    claims_file = repo / ".claude" / "state" / "claims.json"
    reconcile_claims(repo, refined_cat)

    feat = find_entry(refined_cat, feature_id)
    if feat is None:
        raise FeatureNotFoundError(feature_id)
    if feat.get("status") != "claimed":
        raise NotClaimedError(
            f"{feature_id} is '{feat.get('status')}', not 'claimed' — --resume only "
            f"re-owns an existing claim. Claim it normally instead: "
            f"init_work_refined_backlog.py {feature_id}"
        )

    # Same naming convention as claim: worktree dir <F-NNN>-<slug>, branch feat/<F-NNN>.
    slug = slugify(feat["title"])
    worktree_path = repo / ".claude" / "worktrees" / f"{feature_id}-{slug}"
    branch_name = f"feat/{feature_id}"
    wt_meta = repo / ".git" / "worktrees" / f"{feature_id}-{slug}"
    marker = wt_meta / "working-feature.json"

    reconcile_duplicate_worktrees(
        repo,
        refined_cat,
        planned_worktree=(feature_id, worktree_path),
        current_owner=owner,
    )

    recreated = False
    if worktree_path.is_dir() and wt_meta.is_dir():
        # Case (a): worktree intact. If a marker exists it must be for THIS feature.
        if marker.exists():
            marker_feature = json.loads(marker.read_text()).get("feature")
            if marker_feature != feature_id:
                raise RuntimeError(
                    f"marker at {marker} belongs to {marker_feature}, expected "
                    f"{feature_id} — refusing to overwrite"
                )
        # Loud warning (m-2): resuming rewrites ownership; if the previous owner
        # left uncommitted changes behind, say so instead of silently taking
        # over on top of half-done work. No --force needed — just a warning.
        if is_dirty(worktree_path):
            dirty_files = git_run(worktree_path, "status", "--porcelain").stdout.rstrip()
            print(
                f"⚠️  {worktree_path} has UNCOMMITTED changes from the previous "
                f"owner ({feat.get('claimed_by')}):\n{dirty_files}\n"
                f"   Review/commit/stash them before building on top.",
                file=sys.stderr,
            )
    else:
        # Case (b): worktree gone (the drift case). Prune stale worktree metadata
        # so re-adding at the same path can't collide with a dangling admin dir.
        git_run(repo, "worktree", "prune", check=False)
        worktree_path.parent.mkdir(parents=True, exist_ok=True)
        if branch_exists(repo, branch_name):
            # Branch survives: re-attach — prior commits stay intact.
            add_worktree(repo, worktree_path, branch_name)
        else:
            # Branch gone too: recreate branch + worktree from the same base claim uses.
            add_worktree_new_branch(repo, worktree_path, branch_name, "main")
        recreated = True

    # Re-own: fresh marker + upsert the ledger entry (created if missing — heals
    # the catalog-only drift), both owned by the resuming session.
    marker.write_text(
        json.dumps(
            {"feature": feature_id, "owner": owner, "claimed_at": _now(),
                 "session_id": current_session_id()}, indent=2
        )
    )

    def upsert(claims: dict) -> dict:
        entry = claims.get(feature_id) or {}
        entry.setdefault("claimed_at", _now())
        entry.update({"owner": owner, "worktree": str(worktree_path), "resumed_at": _now(),
                      "session_id": current_session_id()})
        claims[feature_id] = entry
        return claims

    mutate_state(claims_file, upsert, default={})

    # Catalog stays `claimed`; refresh claimed_by so status shows the real owner.
    # Commit the catalog whenever it is dirty (M-2): a
    # previous run that crashed between mutate and commit left the catalog
    # change uncommitted — "no change now" must not strand it forever.
    ahead = release_ahead(repo, branch_name)  # before the reown commit below

    def reown(e: dict) -> None:
        e["claimed_by"] = owner

    with file_lock(wt):
        update_entry(refined_cat, feature_id, reown)
        commit_paths(wt, f"chore(catalog): resume {feature_id} (owner -> {owner})",
                     [refined_cat, get_backlog_catalog_path(repo, "epic")])

    return {
        "feature": feature_id,
        "worktree": str(worktree_path),
        "branch": branch_name,
        "owner": owner,
        "recreated": recreated,
        **_next_steps(worktree_path, f"{feature_id}-{slug}", ahead),
    }


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(
        prog="psrw claim",
        description="Claim a refined feature (F-NNN) into an isolated worktree.",
    )
    p.add_argument("feature_id", nargs="?", help="F-NNN; required unless --next")
    p.add_argument("--next", action="store_true", dest="select_next")
    p.add_argument(
        "--resume",
        action="store_true",
        help="re-own (or recreate) the worktree of a feature already claimed "
        "in the catalog — e.g. a fresh session resuming in-flight work",
    )
    p.add_argument(
        "--reopen",
        action="store_true",
        help="recreate feature worktree for an already-shipped feature (status remains shipped)",
    )
    p.add_argument("--owner", default=None)
    p.add_argument("--skip-readiness", action="store_true", help="bypass spec readiness check (for legacy features only)")
    args = p.parse_args()
    if refuse_inside_slot("claim"):
        return 1

    if args.resume and args.select_next:
        print("ERROR: --resume and --next are mutually exclusive", file=sys.stderr)
        return 1
    if args.resume and not args.feature_id:
        print("ERROR: --resume requires a feature id (F-NNN)", file=sys.stderr)
        return 1
    if args.reopen and args.select_next:
        print("ERROR: --reopen and --next are mutually exclusive", file=sys.stderr)
        return 1
    if args.reopen and args.resume:
        print("ERROR: --reopen and --resume are mutually exclusive", file=sys.stderr)
        return 1
    if args.reopen and not args.feature_id:
        print("ERROR: --reopen requires a feature id (F-NNN)", file=sys.stderr)
        return 1

    owner = args.owner or resolve_owner_id()
    repo = find_repo_root(Path.cwd())
    try:
        if args.resume:
            result = resume_feature(repo, args.feature_id, owner=owner)
        else:
            result = claim_feature(
                repo, args.feature_id, owner=owner, select_next=args.select_next,
                skip_readiness=args.skip_readiness, reopen=args.reopen
            )
    except (
        AlreadyClaimedError,
        NoFreeFeatureError,
        NoReleaseInProgressError,
        FeatureNotFoundError,
        FeatureNotReadyError,
        NotClaimedError,
        WipLimitError,
        CatalogEntryNotFoundError,
        GitError,
        ValueError,
        RuntimeError,
    ) as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(json.dumps({"ok": True, **result}))
    if args.resume:
        verb = "Recreated worktree for" if result["recreated"] else "Resumed"
        print(f"\n✅ {verb} {result['feature']} (worktree: {result['worktree']})")
        print(f"   Owner is now {result['owner']} (marker + claims ledger rewritten)")
    elif args.reopen:
        print(f"\n✅ Reopened {result['feature']} (worktree: {result['worktree']})")
        print(f"   Catalog status remains 'shipped'. Edit and run `psrw ship` when done.")
        return 0
    else:
        print(f"\n✅ Claimed {result['feature']} (worktree: {result['worktree']})")
    if result["needs_sync"]:
        print(
            f"   ⚠ release branch is {result['release_ahead']} commit(s) ahead "
            f"(your spec/plan live there): run `psrw sync` in the worktree first"
        )
        print(f"   Plan (available after the sync): {result['plan']}")
    else:
        print(f"   Plan: {result['plan']}")
    print("   Implement: /subagent-driven-development")
    return 0


if __name__ == "__main__":
    sys.exit(main())
