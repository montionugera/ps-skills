"""Release integrity guards (lib/release_integrity.py) and their ship/promote wiring."""
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from lib.release_integrity import (
    check_feature_worktree_for_ship, check_release_for_promote, is_bookkeeping_path,
)
from tests._helpers import git

F = "F-001"
REL = "release/1.1"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """main with one commit, release/1.1 checked out in `rel`, feat/F-001 in a worktree
    whose path contains a space (exercises the shell-quoted recovery hint)."""
    rel = tmp_path / "rel"
    rel.mkdir()
    git(rel, "init", "-q", "-b", "main")
    git(rel, "config", "user.email", "t@t")
    git(rel, "config", "user.name", "T")
    (rel / "README.md").write_text("x\n")
    git(rel, "add", ".")
    git(rel, "commit", "-qm", "init")
    git(rel, "checkout", "-qb", REL)
    git(rel, "worktree", "add", "-q", "-b", f"feat/{F}", str(tmp_path / "feat wt"), REL)
    return rel


def _wt(rel: Path) -> Path:
    return rel.parent / "feat wt"


def _commit(tree: Path, path: str, text: str = "y\n", msg: str = "c") -> str:
    f = tree / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(tree, "add", path)
    git(tree, "commit", "-qm", msg)
    return git(tree, "rev-parse", "HEAD")


def _ship(rel: Path, **kw):
    return check_feature_worktree_for_ship(_wt(rel), rel, F, REL, **kw)


def _merge_into_release(rel: Path, msg: str = f"merge feat/{F} into {REL}") -> None:
    git(rel, "merge", "-q", "--no-ff", "-m", msg, f"feat/{F}")


# ── ship guard ────────────────────────────────────────────────────────────────

def test_ship_ok_with_code_change(repo):
    tip = _commit(_wt(repo), "src/app.py")
    r = _ship(repo)
    assert r.ok and r.substantive_files == ("src/app.py",) and r.details["branch_tip"] == tip


def test_detached_head_refused_with_quoted_recovery_hint(repo):
    wt = _wt(repo)
    _commit(wt, "src/a.py")
    git(wt, "checkout", "-q", "--detach")
    _commit(wt, "src/b.py")
    r = _ship(repo)
    assert not r.ok and r.reason_code == "detached_feature_head"
    assert "HEAD has 1 commit(s) the branch lacks" in r.message
    assert f"git -C {shlex.quote(str(wt.resolve()))} checkout -B feat/{F} HEAD" in r.message
    assert "'" in shlex.quote(str(wt.resolve()))  # the path really needed quoting


def test_detached_head_behind_tip_is_not_told_to_reset_the_branch(repo):
    wt = _wt(repo)
    _commit(wt, "src/a.py")
    _commit(wt, "src/b.py")
    git(wt, "checkout", "-q", "--detach", "HEAD~1")
    r = _ship(repo)
    assert r.reason_code == "detached_feature_head"
    assert f"checkout feat/{F}" in r.message and "checkout -B" not in r.message


def test_detached_head_diverged_gets_no_one_line_fix(repo):
    wt = _wt(repo)
    _commit(wt, "src/a.py")
    _commit(wt, "src/b.py")
    git(wt, "checkout", "-q", "--detach", "HEAD~1")
    _commit(wt, "src/c.py")
    r = _ship(repo)
    assert "by hand" in r.message and "checkout -B" not in r.message


def test_wrong_branch_refused(repo):
    wt = _wt(repo)
    git(wt, "checkout", "-qb", "scratch")
    _commit(wt, "src/a.py")
    r = _ship(repo)
    assert r.reason_code == "wrong_feature_branch"


def test_zero_commits_refused(repo):
    assert _ship(repo).reason_code == "empty_feature_ship"


def test_allow_empty_commit_refused(repo):
    git(_wt(repo), "commit", "-q", "--allow-empty", "-m", "empty")
    r = _ship(repo)
    assert r.reason_code == "empty_feature_ship" and "0 net changed files" in r.message


def test_commit_then_revert_net_zero_refused(repo):
    wt = _wt(repo)
    _commit(wt, "src/a.py")
    git(wt, "revert", "--no-edit", "HEAD")
    assert _ship(repo).reason_code == "empty_feature_ship"


@pytest.mark.parametrize("path", [".claude/refined_backlog/F-001-x/spec.md",
                                  ".claude/idea_backlog/_catalog.json", ".release.json"])
def test_backlog_only_ship_refused_and_escape_hatch(repo, path):
    _commit(_wt(repo), path)
    r = _ship(repo)
    assert r.reason_code == "backlog_only_feature_ship" and r.bookkeeping_files == (path,)
    assert _ship(repo, allow_backlog_only=True).ok


@pytest.mark.parametrize("path", [".claude/team-org.json", ".claude/skills/x/SKILL.md"])
def test_real_claude_config_is_substantive(repo, path):
    assert not is_bookkeeping_path(path)
    _commit(_wt(repo), path)
    assert _ship(repo).ok


@pytest.mark.parametrize("short", [False, True])
def test_idempotent_reship(repo, short):
    tip = _commit(_wt(repo), "src/a.py")
    _merge_into_release(repo)
    sha = tip[:9] if short else tip
    r = _ship(repo, prior_status="shipped", prior_shipped_sha=sha)
    assert r.ok and r.details["reship"]


def test_merged_tip_recovers_whatever_the_catalog_says(repo):
    """Crash between the merge and the catalog write: no status, or a stale shipped_sha."""
    old = _commit(_wt(repo), "src/a.py")
    _commit(_wt(repo), "src/b.py")
    _merge_into_release(repo)
    for kw in ({}, {"prior_status": "shipped", "prior_shipped_sha": old}):
        r = _ship(repo, **kw)
        assert r.ok and r.details["recovered"]


def test_tip_absorbed_by_another_merge_is_not_recovery(repo):
    """feat/B sat on feat/A's tip with no commits of its own; A's merge absorbed it."""
    _commit(_wt(repo), "src/a.py")
    _merge_into_release(repo, msg=f"merge feat/F-999 into {REL}")
    assert _ship(repo).reason_code == "empty_feature_ship"


def test_tip_on_release_line_is_not_mistaken_for_a_merged_branch(repo):
    _commit(_wt(repo), "src/a.py")
    _merge_into_release(repo)
    git(_wt(repo), "reset", "-q", "--hard", REL)  # branch now sits on the release line itself
    assert _ship(repo).reason_code == "empty_feature_ship"


def test_crashed_catalog_recovery_ships_unmerged_code(repo):
    """Catalog says shipped (a crash after mark_shipped) but the code never merged."""
    _commit(_wt(repo), "src/a.py")
    r = _ship(repo, prior_status="shipped")
    assert r.ok and not r.details.get("reship")


def test_missing_explicit_release_branch_fails_closed(repo):
    _commit(_wt(repo), "src/a.py")
    r = check_feature_worktree_for_ship(_wt(repo), repo, F, "release/9.9")
    assert r.reason_code == "missing_release_branch"
    assert check_feature_worktree_for_ship(_wt(repo), repo, F, "").ok  # no ref named: HEAD


# ── promote guard ─────────────────────────────────────────────────────────────

def _promote(rel: Path, entries=None, **kw):
    return check_release_for_promote(rel, "main", REL, catalog_entries=entries,
                                     release_version="1.1", **kw)


def _shipped(sha, **kw):
    return {"id": F, "status": "shipped", "release_version": "1.1", "shipped_sha": sha, **kw}


def test_empty_release_refused(repo):
    assert _promote(repo).reason_code == "empty_release_promote"


def test_backlog_only_release_refused_and_escape_hatch(repo):
    _commit(repo, ".claude/refined_backlog/_catalog.json")
    _commit(repo, ".release.json")
    r = _promote(repo)
    assert r.reason_code == "backlog_only_release_promote" and len(r.bookkeeping_files) == 2
    assert _promote(repo, allow_backlog_only=True).ok


def test_release_with_team_org_change_is_substantive(repo):
    _commit(repo, ".claude/team-org.json")
    assert _promote(repo).ok


def test_shipped_feature_merged_ok(repo):
    tip = _commit(_wt(repo), "src/a.py")
    _merge_into_release(repo)
    assert _promote(repo, [_shipped(tip)]).ok
    assert _promote(repo, [_shipped(tip[:9])]).ok


def test_orphaned_shipped_sha_refused(repo):
    _commit(repo, "src/a.py")
    orphan = _commit(_wt(repo), "src/b.py")  # exists in git, never merged into release
    r = _promote(repo, [_shipped(orphan)])
    assert r.reason_code == "unmerged_shipped_sha" and orphan[:8] in r.message


def test_unknown_shipped_sha_refused(repo):
    _commit(repo, "src/a.py")
    assert _promote(repo, [_shipped("deadbeef" * 5)]).reason_code == "invalid_shipped_sha"


def test_shipped_sha_already_on_main_refused(repo):
    _commit(repo, "src/a.py")
    main_sha = git(repo, "rev-parse", "main")
    assert _promote(repo, [_shipped(main_sha)]).reason_code == "empty_shipped_feature_on_release"


@pytest.mark.parametrize("sha", [None, ""])
def test_active_release_row_without_shipped_sha_refused(repo, sha):
    _commit(repo, "src/a.py")
    r = _promote(repo, [_shipped(sha)])
    assert r.reason_code == "missing_shipped_sha" and F in r.message


def test_legacy_row_without_release_tolerated_and_other_release_ignored(repo):
    _commit(repo, "src/a.py")
    legacy = {"id": "F-000", "status": "shipped"}
    other = {"id": "F-002", "status": "shipped", "release_version": "1.0", "shipped_sha": "nope"}
    assert _promote(repo, [legacy, other]).ok


def test_missing_ref_refused(repo):
    _commit(repo, "src/a.py")
    r = check_release_for_promote(repo, "main", "release/9.9")
    assert r.reason_code == "missing_ref"


# ── wiring: psrw ship / psrw promote ──────────────────────────────────────────

from scripts.init_work_new_release import new_release  # noqa: E402
from scripts.new_idea import new_idea  # noqa: E402
from scripts.promote_idea_to_refined import promote_idea_to_refined  # noqa: E402
from scripts.init_work_refined_backlog import claim_feature  # noqa: E402
from scripts.ship_current_work_to_release import GateFailedError, ship_current_work  # noqa: E402
from scripts.promote_release import ReleaseIntegrityError, _build_parser, promote_release  # noqa: E402

ENGINE = Path(__file__).resolve().parent.parent


def _claimed(repo: Path, owner: str, precheck: str = "exit 0") -> tuple[Path, str]:
    (repo / "scripts").mkdir(exist_ok=True)
    pc = repo / "scripts" / "precheck.sh"
    pc.write_text(f"#!/bin/sh\ntouch \"$PWD/../gate1-ran-$$\"\n{precheck}\n")
    pc.chmod(0o755)
    git(repo, "add", "scripts/")
    git(repo, "commit", "-qm", "stubs")
    git(repo, "push", "-q", "origin", "main")
    new_release(repo, version="1.1")
    feat = promote_idea_to_refined(repo, new_idea(repo, title="F")["id"], allow_empty_spec=True)
    return Path(claim_feature(repo, feat["id"], owner=owner)["worktree"]), feat["id"]


def _release_head(repo: Path) -> str:
    return git(repo, "rev-parse", REL)


def test_ship_refuses_detached_worktree_before_gate1(tmp_repo_with_release, fixed_owner):
    wt, _ = _claimed(tmp_repo_with_release, fixed_owner)
    _commit(wt, "src/a.py")
    git(wt, "checkout", "-q", "--detach")
    before = _release_head(tmp_repo_with_release)
    with pytest.raises(GateFailedError, match="detached HEAD"):
        ship_current_work(wt)
    assert _release_head(tmp_repo_with_release) == before
    assert not list(wt.parent.glob("gate1-ran-*"))  # Gate 1 never ran


def test_ship_backlog_only_needs_flag(tmp_repo_with_release, fixed_owner):
    wt, fid = _claimed(tmp_repo_with_release, fixed_owner)
    _commit(wt, f".claude/refined_backlog/{fid}-f/notes.md")
    with pytest.raises(GateFailedError, match="--allow-backlog-only"):
        ship_current_work(wt)
    assert ship_current_work(wt, allow_backlog_only=True)["ok"]


def test_ship_refuses_branch_moved_during_gate1(tmp_repo_with_release, fixed_owner):
    wt, _ = _claimed(tmp_repo_with_release, fixed_owner,
                     precheck="git commit -q --allow-empty -m sneaky")
    _commit(wt, "src/a.py")
    before = _release_head(tmp_repo_with_release)
    with pytest.raises(GateFailedError, match="moved during Gate 1"):
        ship_current_work(wt)
    assert _release_head(tmp_repo_with_release) == before


def test_ship_refuses_when_release_absorbed_the_tip_during_gate1(tmp_repo_with_release, fixed_owner):
    """Another ship (or a main sync) landed this tip's commits while Gate 1 ran: the
    merge would be a silent no-op, so the under-lock re-check refuses it."""
    wt, fid = _claimed(tmp_repo_with_release, fixed_owner,
                       precheck='git -C ../_release merge -q --no-ff -m race "$(git rev-parse HEAD)"')
    _commit(wt, "src/a.py")
    with pytest.raises(GateFailedError, match="re-checked before the merge"):
        ship_current_work(wt)
    from lib.backlog_paths import get_backlog_catalog_path
    from lib.catalog import find_entry
    assert find_entry(get_backlog_catalog_path(tmp_repo_with_release, "refined"), fid)["status"] != "shipped"


def test_ship_recovers_after_crash_between_merge_and_catalog_write(tmp_repo_with_release, fixed_owner):
    wt, fid = _claimed(tmp_repo_with_release, fixed_owner)
    _commit(wt, "src/a.py")
    git(tmp_repo_with_release / ".claude" / "worktrees" / "_release",
        "merge", "-q", "--no-ff", "-m", f"merge feat/{fid} into {REL}", f"feat/{fid}")
    assert ship_current_work(wt)["ok"]
    from lib.backlog_paths import get_backlog_catalog_path
    from lib.catalog import find_entry
    e = find_entry(get_backlog_catalog_path(tmp_repo_with_release, "refined"), fid)
    assert e["status"] == "shipped" and e["shipped_sha"] == git(wt, "rev-parse", "HEAD")


def test_ship_refuses_feature_that_only_carries_unsynced_main(tmp_repo_with_release, fixed_owner):
    """A hotfix on main not yet synced into release/<v>: a feature that only merged main
    looks substantive before Gate 1; after the under-lock sync it has nothing left."""
    repo = tmp_repo_with_release
    wt, _ = _claimed(repo, fixed_owner)
    _commit(repo, "hotfix.py", msg="hotfix")
    git(repo, "push", "-q", "origin", "main")
    git(wt, "merge", "-q", "--no-edit", "main")
    before = _release_head(repo)
    with pytest.raises(GateFailedError, match="re-checked before the merge"):
        ship_current_work(wt)
    assert _release_head(repo) == before


def test_ship_refuses_unsynced_main_on_criss_cross(tmp_repo_with_release, fixed_owner):
    """Release ahead of main, feature merges main non-fast-forward: two merge bases,
    and a three-dot diff would count the hotfix as the feature's change."""
    repo = tmp_repo_with_release
    wt, _ = _claimed(repo, fixed_owner)
    rel = repo / ".claude" / "worktrees" / "_release"
    _commit(rel, "src/other.py", msg="another feature landed")
    git(wt, "merge", "-q", "--ff-only", REL)
    _commit(repo, "hotfix.py", msg="hotfix")
    git(repo, "push", "-q", "origin", "main")
    git(wt, "merge", "-q", "--no-edit", "main")
    before = _release_head(repo)
    with pytest.raises(GateFailedError, match="re-checked before the merge"):
        ship_current_work(wt)
    assert _release_head(repo) == before


def test_promote_refuses_empty_release_and_flag_allows(tmp_repo_with_release, fixed_owner):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    kw = dict(run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False)
    with pytest.raises(ReleaseIntegrityError, match="Gate 2 did not run"):
        promote_release(repo, **kw)
    assert promote_release(repo, allow_backlog_only=True, **kw)["ok"]


def test_promote_after_real_ship_passes(tmp_repo_with_release, fixed_owner):
    wt, _ = _claimed(tmp_repo_with_release, fixed_owner)
    _commit(wt, "src/a.py")
    ship_current_work(wt)
    assert promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                           push=False, keep=True, use_pr=False)["ok"]


def test_cli_flags():
    assert _build_parser().parse_args(["--allow-backlog-only"]).allow_backlog_only is True
    assert _build_parser().parse_args([]).allow_backlog_only is False
    out = subprocess.run([sys.executable, str(ENGINE / "scripts" / "ship_current_work_to_release.py"),
                          "--help"], capture_output=True, text=True, check=True).stdout
    assert "--allow-backlog-only" in out
