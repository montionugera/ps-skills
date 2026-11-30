"""Every psrw step commits only the files it wrote, never another session's (F-040)."""
import subprocess
from pathlib import Path

import pytest

from lib.backlog_paths import get_release_worktree
from scripts import init_work_new_release
from scripts.epic import epic_fanout, epic_open, epic_verify
from scripts.init_repo import init_repo
from scripts.init_work_new_release import new_release
from scripts.init_work_refined_backlog import claim_feature, resume_feature
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.promote_release import _finalize_release_state
from scripts.ship_current_work_to_release import ship_current_work
from scripts.unclaim import unclaim_feature

FOREIGN = {"stray.txt": "another session's draft\n", "README.md": "test\nanother session's edit\n"}
FOREIGN_STATUS = {"?? stray.txt", " M README.md"}


def _pollute(wt: Path) -> None:
    for name, text in FOREIGN.items():
        (wt / name).write_text(text)


def _status(wt: Path) -> set[str]:
    out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"],
                         cwd=wt, check=True, capture_output=True, text=True).stdout
    return set(out.splitlines())


def _assert_only_foreign_left(wt: Path) -> None:
    assert _status(wt) == FOREIGN_STATUS
    for name, text in FOREIGN.items():
        assert (wt / name).read_text() == text


def _refined(repo: Path) -> dict:
    return promote_idea_to_refined(repo, new_idea(repo, "Fee cap")["id"], allow_empty_spec=True)


def test_idea(tmp_repo_in_release):
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    new_idea(tmp_repo_in_release, "Fee cap")
    _assert_only_foreign_left(rel)


def test_refine_commits_the_edited_idea_spec_too(tmp_repo_in_release, idea_spec):
    repo = tmp_repo_in_release
    rel = get_release_worktree(repo)
    idea = new_idea(repo, "Fee cap")
    idea_spec(repo, idea["id"]).write_text("# Fee cap\n\nApproved.\n")
    _pollute(rel)
    promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)
    _assert_only_foreign_left(rel)


def test_claim(tmp_repo_in_release, fixed_owner):
    feat = _refined(tmp_repo_in_release)
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    claim_feature(tmp_repo_in_release, feat["id"], owner=fixed_owner)
    _assert_only_foreign_left(rel)


def test_resume(tmp_repo_in_release, fixed_owner):
    feat = _refined(tmp_repo_in_release)
    claim_feature(tmp_repo_in_release, feat["id"], owner=fixed_owner)
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    resume_feature(tmp_repo_in_release, feat["id"], owner="new-session")
    _assert_only_foreign_left(rel)


def test_unclaim(tmp_repo_in_release, fixed_owner):
    feat = _refined(tmp_repo_in_release)
    claim_feature(tmp_repo_in_release, feat["id"], owner=fixed_owner)
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    unclaim_feature(tmp_repo_in_release, feat["id"])
    _assert_only_foreign_left(rel)


def test_ship(tmp_repo_with_release, fixed_owner):
    repo = tmp_repo_with_release
    pre = repo / "scripts" / "precheck.sh"
    pre.parent.mkdir()
    pre.write_text("#!/bin/sh\nexit 0\n")
    pre.chmod(0o755)
    subprocess.run(["git", "add", "scripts"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "precheck"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)
    new_release(repo, version="1.1")
    claim = claim_feature(repo, _refined(repo)["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "feature.txt"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=wt, check=True, capture_output=True)
    rel = get_release_worktree(repo)
    _pollute(rel)
    ship_current_work(wt)
    assert (rel / "feature.txt").exists()
    _assert_only_foreign_left(rel)


def test_epic_open_and_fanout(tmp_repo_in_release, fixed_owner):
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    epic_id = epic_open(tmp_repo_in_release, "E")["epic"]["id"]
    _assert_only_foreign_left(rel)
    epic_fanout(tmp_repo_in_release, epic_id, ["alpha", "beta"])
    _assert_only_foreign_left(rel)


def test_epic_verify_commits_catalog_and_check_output(tmp_repo_in_release, fixed_owner):
    repo = tmp_repo_in_release
    epic_id = epic_open(repo, "E")["epic"]["id"]
    epic_fanout(repo, epic_id, ["only slice"])
    rel = get_release_worktree(repo)
    hook = rel / "scripts" / "epic-check.sh"
    hook.parent.mkdir()
    hook.write_text('#!/bin/sh\necho ran > "$PSRW_EPIC_DIR/marker"\n')
    hook.chmod(0o755)
    subprocess.run(["git", "add", "scripts"], cwd=rel, check=True)
    subprocess.run(["git", "commit", "-m", "epic check"], cwd=rel, check=True, capture_output=True)
    _pollute(rel)
    result = epic_verify(repo, epic_id)
    assert (result["rc"], result["entry"]["status"]) == (0, "verified")
    assert list(rel.glob(".claude/epic_backlog/E-*/marker"))
    _assert_only_foreign_left(rel)


def test_promote_finalize(tmp_repo_in_release):
    rel = get_release_worktree(tmp_repo_in_release)
    _pollute(rel)
    assert _finalize_release_state(rel, "1.1") is True
    _assert_only_foreign_left(rel)


def test_new_release(tmp_repo_with_release, monkeypatch):
    real_add = init_work_new_release.add_worktree_new_branch

    def add_then_pollute(repo, worktree, *args, **kwargs):
        real_add(repo, worktree, *args, **kwargs)
        _pollute(worktree)

    monkeypatch.setattr(init_work_new_release, "add_worktree_new_branch", add_then_pollute)
    new_release(tmp_repo_with_release)
    _assert_only_foreign_left(get_release_worktree(tmp_repo_with_release))


def test_init(tmp_repo):
    _pollute(tmp_repo)
    init_repo(tmp_repo)
    _assert_only_foreign_left(tmp_repo)


@pytest.mark.parametrize("folder", ["scripts", "lib"])
def test_no_step_sweeps_the_worktree(folder):
    root = Path(__file__).resolve().parent.parent / folder
    callers = [p.name for p in root.glob("*.py")
               if p.name != "git_ops.py" and "commit_all" in p.read_text()]
    assert callers == []
