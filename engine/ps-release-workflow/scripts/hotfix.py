"""ps-release-workflow:hotfix — create the sibling worktree a hotfix requires."""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from lib.backlog_paths import read_release_state
from lib.git_ops import add_worktree_new_branch, delete_branch_local, remove_worktree
from lib.repo import find_repo_root
from lib.slug import slugify


class HotfixTargetExistsError(Exception):
    """The sibling worktree directory already exists."""


class HotfixWorktreeError(Exception):
    """The hotfix branch or worktree could not be created; nothing is left behind."""


class HotfixFetchError(Exception):
    """`git fetch origin main` failed, so there is no trustworthy base to branch from."""


def create_hotfix_worktree(repo: Path, desc: str) -> dict:
    """Create ../<repo>-hotfix-<slug> on branch hotfix/<slug>, cut from origin/main.

    Fetches first and fails closed (nothing created) if the fetch fails, so
    unpushed or stale local main commits never ride into the hotfix PR.
    Returns `unpushed`: local-main commits not on origin/main (None if that check failed).

    A sibling — NOT .claude/worktrees/ — because the guard blocks the main
    checkout by filesystem location regardless of branch name, and
    .claude/worktrees/ is the claimed-feature area the guard checks markers in.
    """
    repo = Path(repo)
    slug = slugify(desc)
    branch = f"hotfix/{slug}"
    target = repo.parent / f"{repo.name}-hotfix-{slug}"

    if target.exists():
        raise HotfixTargetExistsError(
            f"{target} already exists — reuse it, or pick a different description"
        )

    try:
        fetch = subprocess.run(
            ["git", "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main"],
            cwd=repo, capture_output=True, text=True, timeout=60,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired:
        raise HotfixFetchError(
            "git fetch origin main timed out after 60s — refusing to branch from a possibly stale base"
        ) from None
    if fetch.returncode != 0:
        raise HotfixFetchError(
            f"git fetch origin main failed — refusing to branch from a possibly stale base: "
            f"{fetch.stderr.strip()}"
        )
    log = _run(["git", "log", "--oneline", "origin/main..main"], repo)
    unpushed = log.stdout.splitlines() if log.returncode == 0 else None

    try:
        target.mkdir()
    except FileExistsError:
        raise HotfixTargetExistsError(
            f"{target} already exists — reuse it, or pick a different description"
        ) from None
    branch_existed = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo).returncode == 0
    try:
        add_worktree_new_branch(repo, target, branch, "origin/main", no_track=True)
    except Exception as e:
        _undo_partial_hotfix(repo, target, branch, delete_branch=not branch_existed)
        raise HotfixWorktreeError(f"could not create {branch} at {target}: {e}") from e
    return {"branch": branch, "worktree": str(target), "created": True, "unpushed": unpushed}


def _undo_partial_hotfix(repo: Path, target: Path, branch: str, delete_branch: bool) -> None:
    """Only what this run made: the target it claimed with mkdir, and the branch if it was new."""
    try:
        remove_worktree(repo, target, force=True)
    except Exception:
        pass
    shutil.rmtree(target, ignore_errors=True)
    if delete_branch:
        try:
            delete_branch_local(repo, branch)
        except Exception:
            pass


class HotfixCleanupError(Exception):
    """Cleanup refused: the hotfix PR is not verifiably merged, or a step failed."""


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def cleanup_hotfix(repo: Path, desc: str) -> list[str]:
    """Post-merge cleanup as small, separate, auditable steps.

    Refuses unless `gh` reports the hotfix branch's PR as MERGED — that is what
    makes the force-delete of a squash-merged branch safe (a squash leaves the
    branch un-merged by ancestry, so `branch -d` would always refuse).
    `git worktree remove` runs WITHOUT --force: a dirty worktree is kept.
    """
    repo = Path(repo)
    slug = slugify(desc)
    branch = f"hotfix/{slug}"
    wt = repo.parent / f"{repo.name}-hotfix-{slug}"
    done: list[str] = []

    pr = _run(["gh", "pr", "view", branch, "--json", "state", "--jq", ".state"], repo)
    if pr.returncode != 0 or pr.stdout.strip() != "MERGED":
        raise HotfixCleanupError(
            f"PR for {branch} is not MERGED (gh: {pr.stdout.strip() or pr.stderr.strip()}) — refusing"
        )

    if _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() == "main":
        _run(["git", "fetch", "-q", "origin", "main"], repo)
        ff = _run(["git", "merge", "--ff-only", "origin/main"], repo)
        done.append("main fast-forwarded" if ff.returncode == 0 else f"main ff skipped: {ff.stderr.strip()}")

    if wt.exists():
        rm = _run(["git", "worktree", "remove", str(wt)], repo)
        if rm.returncode != 0:
            raise HotfixCleanupError(f"worktree kept (dirty?): {rm.stderr.strip()}")
        done.append(f"worktree removed: {wt}")

    if _run(["git", "rev-parse", "--verify", "-q", branch], repo).returncode == 0:
        _run(["git", "branch", "-D", branch], repo)
        done.append(f"local branch deleted: {branch}")

    if _run(["git", "ls-remote", "--exit-code", "--heads", "origin", branch], repo).returncode == 0:
        _run(["git", "push", "origin", "--delete", branch], repo)
        done.append(f"remote branch deleted: {branch}")
    return done


def main() -> int:
    import argparse
    p = argparse.ArgumentParser(
        prog="psrw hotfix",
        description="Create a sibling hotfix worktree. Does NOT install deps, "
                    "commit, or open a PR — it prints that checklist.",
    )
    p.add_argument("desc", nargs="?", help="short description, e.g. 'mt5 idor'")
    p.add_argument("--cleanup", action="store_true",
                   help="post-merge: ff main, remove the worktree, delete the hotfix branch "
                        "(refuses unless the PR is MERGED)")
    p.add_argument("--sync-release", action="store_true",
                   help="alias for `psrw sync-main`: merge main into the in-progress "
                        "release/<v> and run Gate 1")
    p.add_argument("--deploy", action="store_true",
                   help="with --sync-release: run the local deploy after the sync")
    args = p.parse_args()
    if args.sync_release and args.desc:
        p.error("--sync-release takes no description (it is `psrw sync-main`)")
    if not args.sync_release and not args.desc:
        p.error("a description is required (or pass --sync-release)")
    if args.deploy and not args.sync_release:
        p.error("--deploy only applies with --sync-release")

    repo = find_repo_root(Path.cwd())
    if args.cleanup:
        if args.sync_release or not args.desc:
            p.error("--cleanup needs a description and cannot combine with --sync-release")
        try:
            for line in cleanup_hotfix(repo, args.desc):
                print(f"✅ {line}")
        except HotfixCleanupError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        return 0
    if args.sync_release:
        # One code path: the alias delegates to `psrw sync-main`.
        # One code path: the alias forwards its flags to `psrw sync-main`.
        import scripts.sync_main as sync_main_mod
        return sync_main_mod.main(["--deploy"] if args.deploy else [])

    try:
        result = create_hotfix_worktree(repo, args.desc)
    except (HotfixTargetExistsError, HotfixFetchError, HotfixWorktreeError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if result["unpushed"] is None:
        print("WARNING: could not check for unpushed local main commits (git log origin/main..main failed)",
              file=sys.stderr)
    elif result["unpushed"]:
        print("WARNING: local main has commits not on origin/main; they are NOT in this hotfix:",
              file=sys.stderr)
        for line in result["unpushed"]:
            print(f"  {line}", file=sys.stderr)

    wt = result["worktree"]
    print(json.dumps({"ok": True, **{k: v for k, v in result.items() if k != "unpushed"}}))
    print(f"\n✅ Hotfix worktree ready: {wt}")
    print(f"   branch: {result['branch']} (cut from origin/main)\n")
    print("   Remaining steps — this script deliberately does none of them:")
    print(f"     1. cd {wt}")
    print("     2. install deps (a fresh worktree has NO node_modules / venv)")
    print("     3. make the fix")
    print("     4. run the repo's verification with VISIBLE exit codes")
    print("     5. commit — a NEW commit, never `git commit --amend`")
    print("     6. push, open a PR to main, babysit CI, squash-merge")
    print(f"     7. after merge, clean up: psrw hotfix --cleanup \"{args.desc}\"")
    state = read_release_state(repo)
    if state:
        print(f"     8. release/{state['version']} is in progress — the hotfix reaches it "
              f"automatically at the next psrw ship / psrw promote.")
        print("        To absorb it now (e.g. to redeploy locally): psrw sync-main --deploy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
