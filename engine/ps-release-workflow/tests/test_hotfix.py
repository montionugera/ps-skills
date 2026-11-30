"""hotfix.py creates the sibling worktree the guard requires, and nothing more."""
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.hotfix import create_hotfix_worktree, HotfixTargetExistsError


def test_creates_sibling_worktree_on_a_hotfix_branch(tmp_repo_with_release):
    result = create_hotfix_worktree(tmp_repo_with_release, "mt5 idor")
    wt = Path(result["worktree"])

    assert wt.is_dir(), "worktree directory was not created"
    assert wt.parent == tmp_repo_with_release.parent, "worktree must be a SIBLING of the repo"
    assert wt.name == f"{tmp_repo_with_release.name}-hotfix-mt5-idor"
    assert result["branch"] == "hotfix/mt5-idor"

    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=wt,
                            capture_output=True, text=True).stdout.strip()
    assert branch == "hotfix/mt5-idor"


def test_worktree_is_not_inside_claude_worktrees(tmp_repo_with_release):
    """The guard blocks the main checkout by LOCATION, so the hotfix tree must be
    a sibling — not under .claude/worktrees/, which is the claimed-feature area."""
    result = create_hotfix_worktree(tmp_repo_with_release, "quick")
    assert ".claude/worktrees" not in result["worktree"]


def test_refuses_when_the_target_already_exists(tmp_repo_with_release):
    create_hotfix_worktree(tmp_repo_with_release, "dupe")
    with pytest.raises(HotfixTargetExistsError):
        create_hotfix_worktree(tmp_repo_with_release, "dupe")


def test_does_not_commit_or_install(tmp_repo_with_release):
    before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_repo_with_release,
                            capture_output=True, text=True).stdout
    result = create_hotfix_worktree(tmp_repo_with_release, "noop")
    after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_repo_with_release,
                           capture_output=True, text=True).stdout
    assert before == after, "hotfix must not commit anything"
    assert not (Path(result["worktree"]) / "node_modules").exists()


def test_hotfix_cli_hints_how_the_open_release_gets_the_hotfix(tmp_repo_in_release, capsys, monkeypatch):
    from scripts.hotfix import main
    monkeypatch.chdir(tmp_repo_in_release)
    monkeypatch.setattr(sys, "argv", ["hotfix", "cli-test"])
    assert main() == 0
    out = capsys.readouterr().out
    assert "release/1.1 is in progress" in out
    assert "next psrw ship / psrw promote" in out
    assert "psrw sync-main" in out


def test_hotfix_cli_omits_the_release_hint_when_no_release(tmp_repo_with_release, capsys, monkeypatch):
    from scripts.hotfix import main
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["hotfix", "no-rel-test"])
    assert main() == 0
    out = capsys.readouterr().out
    assert "is in progress" not in out and "sync-main" not in out


# --- --cleanup ---------------------------------------------------------------
import scripts.hotfix as hotfix_mod


def _fake_gh(monkeypatch, state):
    real = hotfix_mod._run

    def run(cmd, cwd):
        if cmd[:3] == ["gh", "pr", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{state}\n", stderr="")
        if cmd[:2] == ["git", "fetch"] or cmd[:3] == ["git", "ls-remote", "--exit-code"]:
            return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="")  # no remote
        return real(cmd, cwd)

    monkeypatch.setattr(hotfix_mod, "_run", run)


def test_cleanup_refuses_unless_pr_is_merged(tmp_repo_with_release, monkeypatch):
    create_hotfix_worktree(tmp_repo_with_release, "keepme")
    _fake_gh(monkeypatch, "OPEN")
    with pytest.raises(hotfix_mod.HotfixCleanupError):
        hotfix_mod.cleanup_hotfix(tmp_repo_with_release, "keepme")
    wt = tmp_repo_with_release.parent / f"{tmp_repo_with_release.name}-hotfix-keepme"
    assert wt.is_dir(), "nothing may be removed when the PR is not merged"


def test_cleanup_removes_worktree_and_branch_when_merged(tmp_repo_with_release, monkeypatch):
    create_hotfix_worktree(tmp_repo_with_release, "gone")
    _fake_gh(monkeypatch, "MERGED")
    done = hotfix_mod.cleanup_hotfix(tmp_repo_with_release, "gone")
    wt = tmp_repo_with_release.parent / f"{tmp_repo_with_release.name}-hotfix-gone"
    assert not wt.exists()
    branches = subprocess.run(["git", "branch", "--list", "hotfix/gone"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert branches.strip() == ""
    assert any("worktree removed" in d for d in done)


def test_cleanup_keeps_a_dirty_worktree(tmp_repo_with_release, monkeypatch):
    result = create_hotfix_worktree(tmp_repo_with_release, "dirty")
    (Path(result["worktree"]) / "untracked.txt").write_text("x")
    (Path(result["worktree"]) / "tracked.txt").write_text("x")
    subprocess.run(["git", "add", "tracked.txt"], cwd=result["worktree"])
    _fake_gh(monkeypatch, "MERGED")
    with pytest.raises(hotfix_mod.HotfixCleanupError):
        hotfix_mod.cleanup_hotfix(tmp_repo_with_release, "dirty")
    assert Path(result["worktree"]).is_dir()


def test_branches_from_origin_main_not_local_main_and_warns(tmp_repo_with_release, capsys, monkeypatch):
    from scripts.hotfix import main
    from tests._helpers import git
    repo = tmp_repo_with_release
    (repo / "local-only.txt").write_text("x")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "unpushed local work")
    local_sha = git(repo, "rev-parse", "HEAD")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["hotfix", "from-origin"])
    assert main() == 0
    captured = capsys.readouterr()

    wt = repo.parent / f"{repo.name}-hotfix-from-origin"
    assert git(wt, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main")
    assert git(wt, "rev-parse", "HEAD") != local_sha
    assert not (wt / "local-only.txt").exists()
    assert "unpushed local work" in captured.err
    assert local_sha[:7] in captured.err


def test_fetches_origin_so_the_branch_has_commits_pushed_elsewhere(tmp_repo_with_release, tmp_path):
    from tests._helpers import git
    repo = tmp_repo_with_release
    origin = git(repo, "remote", "get-url", "origin")
    other = tmp_path / "other-clone"
    git(tmp_path, "clone", "-q", "-b", "main", origin, str(other))
    (other / "from-elsewhere.txt").write_text("y")
    git(other, "add", ".")
    git(other, "-c", "user.email=a@b.c", "-c", "user.name=o", "commit", "-m", "pushed elsewhere")
    git(other, "push", "-q", "origin", "main")

    result = create_hotfix_worktree(repo, "fresh")
    assert (Path(result["worktree"]) / "from-elsewhere.txt").exists()


def test_fetch_failure_creates_nothing(tmp_repo_with_release):
    from scripts.hotfix import HotfixFetchError
    from tests._helpers import git
    repo = tmp_repo_with_release
    git(repo, "remote", "remove", "origin")

    with pytest.raises(HotfixFetchError):
        create_hotfix_worktree(repo, "no-remote")

    assert not (repo.parent / f"{repo.name}-hotfix-no-remote").exists()
    assert git(repo, "branch", "--list", "hotfix/no-remote") == ""


def test_fetch_failure_cli_exits_nonzero(tmp_repo_with_release, capsys, monkeypatch):
    from scripts.hotfix import main
    from tests._helpers import git
    repo = tmp_repo_with_release
    git(repo, "remote", "remove", "origin")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["hotfix", "no-remote"])
    assert main() != 0
    assert "origin" in capsys.readouterr().err
    assert not (repo.parent / f"{repo.name}-hotfix-no-remote").exists()


def test_hotfix_branch_does_not_track_origin_main(tmp_repo_with_release):
    repo = tmp_repo_with_release
    create_hotfix_worktree(repo, "no-upstream")
    probe = subprocess.run(["git", "rev-parse", "--abbrev-ref", "hotfix/no-upstream@{upstream}"],
                           cwd=repo, capture_output=True, text=True)
    assert probe.returncode != 0
    cfg = subprocess.run(["git", "config", "--get-regexp", "branch.hotfix/no-upstream"],
                         cwd=repo, capture_output=True, text=True)
    assert cfg.stdout == ""


def test_fetch_uses_explicit_refspec_timeout_and_no_prompt(tmp_repo_with_release, monkeypatch):
    seen = {}
    real_run = subprocess.run

    def spy(cmd, *a, **kw):
        if cmd[:2] == ["git", "fetch"]:
            seen.update(cmd=cmd, timeout=kw.get("timeout"), env=kw.get("env"))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(hotfix_mod.subprocess, "run", spy)
    create_hotfix_worktree(tmp_repo_with_release, "spy")
    assert "+refs/heads/main:refs/remotes/origin/main" in seen["cmd"]
    assert seen["timeout"] == 60
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_fetch_timeout_fails_closed(tmp_repo_with_release, monkeypatch):
    from scripts.hotfix import HotfixFetchError
    real_run = subprocess.run

    def hang(cmd, *a, **kw):
        if cmd[:2] == ["git", "fetch"]:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(hotfix_mod.subprocess, "run", hang)
    repo = tmp_repo_with_release
    with pytest.raises(HotfixFetchError, match="timed out"):
        create_hotfix_worktree(repo, "hang")
    assert not (repo.parent / f"{repo.name}-hotfix-hang").exists()


def test_failed_unpushed_check_is_reported_not_silenced(tmp_repo_with_release, capsys, monkeypatch):
    from scripts.hotfix import main
    real_run = subprocess.run

    def fail_log(cmd, *a, **kw):
        if cmd[:2] == ["git", "log"]:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad revision")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(hotfix_mod.subprocess, "run", fail_log)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["hotfix", "log-fails"])
    assert main() == 0
    assert "could not check for unpushed" in capsys.readouterr().err


def test_existing_branch_gives_clear_error_without_traceback(tmp_repo_with_release, capsys, monkeypatch):
    from scripts.hotfix import main
    from tests._helpers import git
    repo = tmp_repo_with_release
    git(repo, "branch", "hotfix/dupe")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["hotfix", "dupe"])
    assert main() == 1
    err = capsys.readouterr().err
    assert "hotfix/dupe" in err and "Traceback" not in err
    assert git(repo, "branch", "--list", "hotfix/dupe") != ""


def test_seed_failure_removes_worktree_and_branch(tmp_repo_with_release, monkeypatch):
    from scripts.hotfix import HotfixWorktreeError
    from tests._helpers import git
    import lib.git_ops as git_ops

    def boom(*a, **kw):
        raise OSError("seed failed")

    monkeypatch.setattr(git_ops, "_seed_graft_if_present", boom)
    repo = tmp_repo_with_release
    with pytest.raises(HotfixWorktreeError):
        create_hotfix_worktree(repo, "seedfail")
    assert not (repo.parent / f"{repo.name}-hotfix-seedfail").exists()
    assert git(repo, "branch", "--list", "hotfix/seedfail") == ""
    assert "seedfail" not in git(repo, "worktree", "list")


def test_a_failed_add_never_touches_a_target_another_run_made(tmp_repo_with_release, monkeypatch):
    from scripts.hotfix import HotfixTargetExistsError
    import scripts.hotfix as hotfix_mod
    repo = tmp_repo_with_release
    target = repo.parent / f"{repo.name}-hotfix-race"
    real_mkdir = Path.mkdir

    def other_run_wins(self, *a, **kw):
        if self == target:
            real_mkdir(self)
            (self / "theirs.txt").write_text("other run")
        return real_mkdir(self, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", other_run_wins)
    with pytest.raises(HotfixTargetExistsError):
        create_hotfix_worktree(repo, "race")
    assert (target / "theirs.txt").read_text() == "other run"


def test_cleanup_failure_still_reports_the_worktree_error(tmp_repo_with_release, monkeypatch):
    from scripts.hotfix import HotfixWorktreeError
    import scripts.hotfix as hotfix_mod

    def add_fails(*a, **kw):
        raise OSError("add failed")

    def remove_fails(*a, **kw):
        raise subprocess.CalledProcessError(1, ["git", "worktree", "remove"])

    monkeypatch.setattr(hotfix_mod, "add_worktree_new_branch", add_fails)
    monkeypatch.setattr(hotfix_mod, "remove_worktree", remove_fails)
    with pytest.raises(HotfixWorktreeError):
        create_hotfix_worktree(tmp_repo_with_release, "cleanupfail")
