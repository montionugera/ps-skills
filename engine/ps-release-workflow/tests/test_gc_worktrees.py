"""Tests for scripts/gc_worktrees.py and psrw gc command."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib import worktree_gc
from scripts import gc_worktrees as gc_mod
from scripts.gc_worktrees import collect_worktree_status, main as gc_main
from tests._helpers import gc_lock_held
from scripts.init_work_new_release import new_release
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.init_work_refined_backlog import claim_feature


def _setup_shipped_worktree(repo: Path, owner: str) -> tuple[dict, Path]:
    new_release(repo, version="1.1")
    idea = new_idea(repo, title="Shipped feature")
    feat = promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)
    claim = claim_feature(repo, feat["id"], owner=owner)
    wt = Path(claim["worktree"])

    (wt / "code.py").write_text("# done\n")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: done"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    cat_path = repo / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
            e["release_version"] = "1.1"
    cat_path.write_text(json.dumps(entries, indent=2))
    return feat, wt


def test_gc_dry_run_reports_without_deleting(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--idle-hours", "0"])

    exit_code = gc_main()
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "REMOVE" in captured.out
    assert "1 worktree(s) eligible for removal" in captured.out
    # Worktree must still exist
    assert wt.is_dir()


def test_gc_apply_removes_eligible_worktree(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    claims_file = tmp_repo_with_release / ".claude" / "state" / "claims.json"
    assert feat["id"] in json.loads(claims_file.read_text())

    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--apply", "--idle-hours", "0"])

    exit_code = gc_main()
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Removed worktree:" in captured.out
    assert not wt.exists()

    # Claims ledger entry should be cleaned up
    assert feat["id"] not in json.loads(claims_file.read_text())


def test_gc_keeps_active_claimed_worktree(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="In progress")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--apply", "--idle-hours", "0"])

    exit_code = gc_main()
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "KEEP" in captured.out
    assert wt.is_dir()


def test_gc_force_overrides_idle_window(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.chdir(tmp_repo_with_release)
    # Default 24h idle window, but --force provided
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--apply", "--force"])

    exit_code = gc_main()
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "Removed worktree:" in captured.out
    assert not wt.exists()


def test_gc_refuses_when_release_is_frozen(tmp_repo_with_release: Path, monkeypatch, capsys):
    from lib.release_freeze import freeze_release
    freeze_release(tmp_repo_with_release, "1.1")

    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc"])

    exit_code = gc_main()
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "release is frozen" in captured.err


def test_gc_json_output(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--json", "--idle-hours", "0"])

    exit_code = gc_main()
    assert exit_code == 0
    captured = capsys.readouterr()
    items = json.loads(captured.out)
    assert isinstance(items, list)
    assert len(items) == 1
    assert items[0]["feature"] == feat["id"]
    assert items[0]["verdict"] == "remove"


@pytest.mark.parametrize("extra", [[], ["--force"]])
def test_gc_apply_rechecks_process_inside_lock(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys, extra
):
    """A process that enters the worktree after the report but before the lock keeps it."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.setattr(worktree_gc, "liveness_refusal", lambda p, **kw: None)
    lock_seen = []

    def entered_late(p: Path, **kw):
        lock_seen.append(gc_lock_held(tmp_repo_with_release, p))
        return worktree_gc.L1_REASON

    monkeypatch.setattr(gc_mod, "liveness_refusal", entered_late)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--apply", "--idle-hours", "0", *extra])

    assert gc_main() == 1
    captured = capsys.readouterr()
    assert "REMOVE" in captured.out
    assert "Skipping" in captured.err and worktree_gc.L1_REASON in captured.err
    assert lock_seen == [True]
    assert wt.is_dir()


def test_gc_apply_force_rechecks_container_mount_inside_lock(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """L2 is re-checked inside the lock too, so --force on a dirty mounted worktree keeps it."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    (wt / "scratch.txt").write_text("dirty")
    monkeypatch.setattr(worktree_gc, "liveness_refusal", lambda p, **kw: None)
    monkeypatch.setattr(gc_mod, "liveness_refusal", lambda p, **kw: worktree_gc.L2_REASON)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--apply", "--force", "--idle-hours", "0"])

    assert gc_main() == 1
    assert wt.is_dir()
    captured = capsys.readouterr()
    assert "REMOVE (FORCED)" in captured.out
    assert "Skipping" in captured.err and worktree_gc.L2_REASON in captured.err


@pytest.mark.skipif(__import__("shutil").which("lsof") is None, reason="needs lsof")
def test_gc_from_a_shell_inside_the_worktree_keeps_it(tmp_repo_with_release: Path, fixed_owner: str):
    """Real processes: shell (cwd = worktree) -> psrw -> gc script. Only gc and its
    parent psrw are skipped; the shell is a live session, so --apply must keep it."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    psrw = Path(gc_mod.__file__).resolve().parent.parent / "bin" / "psrw"
    cp = subprocess.run(
        ["sh", "-c", f'"{psrw}" gc --apply --idle-hours 0 --repo "{tmp_repo_with_release}"; exit $?'],
        cwd=wt, capture_output=True, text=True,
    )
    assert wt.is_dir(), cp.stdout + cp.stderr
    assert cp.returncode == 0
    assert "L1:" in cp.stdout and "lsof" not in cp.stderr


def _detach(wt: Path) -> None:
    subprocess.run(["git", "checkout", "-q", "--detach"], cwd=wt, check=True)


def _git_op(op: str):
    def apply(wt: Path) -> None:
        gitdir = Path(subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=wt, text=True).strip())
        (gitdir / op).write_text("0" * 40)
    return apply


@pytest.mark.parametrize("mode", [["--apply"], ["--dry-run"]])
@pytest.mark.parametrize("hazard, busy, reason", [
    (_git_op("MERGE_HEAD"), False, "S6:"),
    (_git_op("REBASE_HEAD"), False, "S6:"),
    (_git_op("REVERT_HEAD"), False, "S6:"),
    (lambda wt: subprocess.run(["git", "worktree", "lock", str(wt)], cwd=wt, check=True), False, "S7:"),
    (_detach, False, "S8:"),
    (lambda wt: None, "process", "L1:"),
    (lambda wt: None, "container", "L2:"),
])
def test_gc_force_never_overrides_non_overridable_check_on_dirty_worktree(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys, mode, hazard, busy, reason
):
    """--force overrides S4/S5/L3 only: a dirty worktree that also trips S6/S8/L1 stays KEEP."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    (wt / "scratch.txt").write_text("dirty")
    hazard(wt)
    monkeypatch.setattr(worktree_gc, "has_running_process_in", lambda p, **kw: busy == "process")
    monkeypatch.setattr(worktree_gc, "is_container_mounting", lambda p: busy == "container")
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(sys, "argv", ["psrw-gc", "--force", "--idle-hours", "0", *mode])

    assert gc_main() == 0
    out = capsys.readouterr().out
    assert "FORCED" not in out and "Removed worktree" not in out
    assert "KEEP" in out and reason in out
    assert wt.is_dir()


def _backdate(wt: Path, hours: float = 48.0) -> None:
    import os, time
    # Work files first, then one status to refresh the index's stat cache, then the gitdir:
    # an idle tree has an index newer than its files, so git status leaves the index alone.
    for top, age in ((wt, hours + 1), (worktree_gc.get_worktree_gitdir(wt), hours)):
        if age == hours:
            subprocess.run(["git", "status", "--porcelain"], cwd=wt, check=True, capture_output=True)
        old = time.time() - age * 3600
        for root, dirs, files in os.walk(top, topdown=False):
            for name in files + dirs:
                os.utime(os.path.join(root, name), (old, old), follow_symlinks=False)
        os.utime(top, (old, old))


def test_gc_apply_rechecks_idle_window_inside_lock(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    """AC-5: a worktree touched between the scan and the lock is kept (L3), unless --force."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.setattr(worktree_gc, "liveness_refusal", lambda p, **kw: None)
    monkeypatch.setattr(gc_mod, "liveness_refusal", lambda p, **kw: None)
    items = collect_worktree_status(tmp_repo_with_release, idle_window_hours=0)
    assert [i["verdict"] for i in items] == ["remove"]

    result = gc_mod.run_gc_apply(tmp_repo_with_release, idle_window_hours=24.0, items=items, quiet=True)
    assert result["removed"] == []
    assert result["failed"][0]["reason"].startswith("L3:")
    assert wt.is_dir()

    result = gc_mod.run_gc_apply(tmp_repo_with_release, force=True, idle_window_hours=24.0, items=items, quiet=True)
    assert result["removed"] == [wt.name]
    assert not wt.exists()


def test_gc_apply_force_cannot_bypass_l2_inside_lock(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    items = collect_worktree_status(tmp_repo_with_release, idle_window_hours=0)
    monkeypatch.setattr(gc_mod, "liveness_refusal", lambda p, **kw: worktree_gc.L2_REASON)
    result = gc_mod.run_gc_apply(tmp_repo_with_release, force=True, idle_window_hours=24.0, items=items, quiet=True)
    assert result["failed"] == [{"name": wt.name, "reason": worktree_gc.L2_REASON}]
    assert wt.is_dir()


def test_run_gc_apply_reclaims_idle_shipped_worktree_without_force(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """AC-6 (reclaim half): an old, idle, clean shipped worktree goes with the default 24h window."""
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    monkeypatch.setattr(worktree_gc, "liveness_refusal", lambda p, **kw: None)
    monkeypatch.setattr(gc_mod, "liveness_refusal", lambda p, **kw: None)
    _backdate(wt)
    result = gc_mod.run_gc_apply(tmp_repo_with_release, quiet=True)
    assert result["removed"] == [wt.name], result
    assert not wt.exists()


def test_run_gc_apply_records_a_mid_loop_error_and_keeps_going(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat, wt = _setup_shipped_worktree(tmp_repo_with_release, fixed_owner)
    items = collect_worktree_status(tmp_repo_with_release, idle_window_hours=0)
    ghost = dict(items[0], name="ghost", path=str(wt.parent / "ghost"), feature=None)

    def boom(p, **kw):
        raise OSError("lock dir vanished")
    monkeypatch.setattr(gc_mod, "liveness_refusal", boom)
    result = gc_mod.run_gc_apply(tmp_repo_with_release, idle_window_hours=0, items=items + [ghost], quiet=True)
    assert result["failed"] == [{"name": wt.name, "reason": "OSError: lock dir vanished"}]
    assert wt.is_dir()
