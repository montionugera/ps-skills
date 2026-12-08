"""Tests for lib/worktree_gc.py safety checks (S1-S8, L1-L3)."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from lib import worktree_gc
from lib.worktree_gc import has_running_process_in, removable
from scripts.init_work_new_release import new_release
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.init_work_refined_backlog import claim_feature


def test_identity_rejects_release_worktree(tmp_repo_with_release: Path):
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    ok, reason = removable(tmp_repo_with_release, rel_wt)
    assert not ok
    assert "S1: identity is _release worktree" in reason


def test_identity_rejects_main_repo(tmp_repo_with_release: Path):
    ok, reason = removable(tmp_repo_with_release, tmp_repo_with_release)
    assert not ok
    assert "S1: path is main repository checkout" in reason


def test_freshly_claimed_feature_with_uncommitted_edits_is_kept(tmp_repo_with_release: Path, fixed_owner: str):
    """F1 regression: Freshly claimed feature branched from main must NOT be removed."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="F1 test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    # Uncommitted edits in freshly claimed worktree
    (wt / "work.txt").write_text("hello")

    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    # Status is 'claimed', not 'shipped'/'promoted'
    assert "S2:" in reason or "S4:" in reason


def test_shipped_feature_clean_is_removable(tmp_repo_with_release: Path, fixed_owner: str):
    """F1 regression (other direction): Shipped feature with matched shipped_sha is removable."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Shipped test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    # Commit work
    (wt / "feature.txt").write_text("done")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: done"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    # Update catalog to status: shipped with shipped_sha
    cat_path = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
            e["release_version"] = "1.1"
    cat_path.write_text(json.dumps(entries, indent=2))

    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok
    assert reason == "removable"


def test_locked_worktree_is_kept(tmp_repo_with_release: Path, fixed_owner: str):
    """S7 check: Locked worktrees must never be removed."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Locked test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    # Commit work & update catalog
    (wt / "feature.txt").write_text("done")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: done"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    cat_path = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
    cat_path.write_text(json.dumps(entries, indent=2))

    # Lock worktree
    subprocess.run(["git", "worktree", "lock", "--reason", "pinned by user", str(wt)], cwd=tmp_repo_with_release, check=True)

    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert "S7: worktree is locked" in reason


def test_non_allowlisted_ignored_file_is_kept(tmp_repo_with_release: Path, fixed_owner: str):
    """S5 check: Unallowlisted ignored files (.env.local, notes.txt) keep worktree."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Ignored test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    (wt / ".gitignore").write_text(".env.local\nnode_modules/\n.pytest_cache/\n")
    (wt / "feature.txt").write_text("done")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: done"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    cat_path = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
    cat_path.write_text(json.dumps(entries, indent=2))

    # Allowlisted ignored file (node_modules) should pass S5
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "dummy.js").write_text("console.log(1)")
    # Nested allowlisted directory and agent/graft/obsidian artifacts should also pass S5
    nested_cache = wt / "packages" / "sub" / ".pytest_cache"
    nested_cache.mkdir(parents=True)
    (nested_cache / "cache.json").write_text("{}")
    for rel in [".obsidian/workspace.json", ".adal/skills/graft/SKILL.md", "docs/spec.html", ".vscode/settings.json"]:
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("generated")
    (wt / ".gitignore").write_text(".env.local\nnode_modules/\n.pytest_cache/\n.obsidian/\n.adal/\n.vscode/\ndocs/*.html\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "chore: gitignore"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["shipped_sha"] = head_sha
    cat_path.write_text(json.dumps(entries, indent=2))
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason

    # Non-allowlisted ignored file (.env.local) must fail S5
    (wt / ".env.local").write_text("SECRET=123")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert "S5: non-allowlisted ignored file present" in reason


def test_shipped_feature_with_post_ship_commits_is_kept(tmp_repo_with_release: Path, fixed_owner: str):
    """S3 check: Extra commits made after shipping keep worktree."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Post-ship commit test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    (wt / "feature.txt").write_text("v1")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: v1"], cwd=wt, check=True)
    shipped_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    cat_path = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = shipped_sha
    cat_path.write_text(json.dumps(entries, indent=2))

    # Extra commit made after shipping
    (wt / "extra.txt").write_text("extra")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: extra"], cwd=wt, check=True)

    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert "S3: worktree HEAD has 1 unpushed/unshipped commit(s)" in reason


def test_s5_allowlists_ide_build_and_cache_dirs(tmp_repo_with_release: Path, fixed_owner: str):
    """S5: .idea, target-agy, builds, studio-cache (and nested files) are regenerable;
    an unknown ignored user file still keeps the worktree."""
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="S5 allowlist test")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    wt = Path(claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)["worktree"])

    (wt / ".gitignore").write_text(".idea/\ntarget-agy/\nbuilds/\nstudio-cache/\nnotes.txt\n")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-qm", "chore: gitignore"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()
    cat_path = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
    cat_path.write_text(json.dumps(entries, indent=2))

    for rel in [".idea/workspace.xml", "target-agy/out/a.bin", "builds/x/y.zip",
                "studio-cache/z.dat", "pkg/sub/.idea/misc.xml", "pkg/studio-cache/deep/c.bin"]:
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("generated")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason

    (wt / "notes.txt").write_text("my notes")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert reason == "S5: non-allowlisted ignored file present: notes.txt"


def _prepare_shipped_worktree(repo: Path, owner: str, title: str, gitignore: str) -> Path:
    new_release(repo, version="1.1")
    idea = new_idea(repo, title=title)
    feat = promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)
    wt = Path(claim_feature(repo, feat["id"], owner=owner)["worktree"])
    (wt / ".gitignore").write_text(gitignore)
    subprocess.run(["git", "rm", "-q", "-r", "--cached", "--ignore-unmatch", ".claude/state"], cwd=wt, check=True)
    shutil.rmtree(wt / ".claude" / "state", ignore_errors=True)
    subprocess.run(["git", "add", ".gitignore"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-qm", "chore: gitignore"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()
    cat_path = repo / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat_path.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["shipped_sha"] = head_sha
    cat_path.write_text(json.dumps(entries, indent=2))
    return wt


def test_s5_allowlists_claude_state_and_empty_ignored_dirs_only(tmp_repo_with_release: Path, fixed_owner: str):
    """S5: root-anchored .claude/state/ and empty real ignored dir trees pass;
    unrelated state dirs, nested .claude/state, prefix collisions, hidden files,
    non-ASCII/space paths, and symlinks fail closed."""
    wt = _prepare_shipped_worktree(
        tmp_repo_with_release,
        fixed_owner,
        "S5 claude state and empty dir",
        (
            ".claude/state\n"
            ".claude/state-backup/\n"
            ".claude/settings.local.json\n"
            "state/\n"
            "sub/.claude/state/\n"
            "empty-ignored/\n"
            "dir with space/\n"
            "โน้ต.txt\n"
        ),
    )

    # 1. Empty .claude/state/ passes S5
    (wt / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason

    # 2. Files inside root .claude/state/ pass S5
    (wt / ".claude" / "state" / "runtime-perf-report.json").write_text('{"ok": true}\n')
    (wt / ".claude" / "state" / "wave-ledger.json").write_text("{}\n")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason

    # 3. Nested empty real ignored dir tree passes S5
    (wt / "empty-ignored" / "nested").mkdir(parents=True)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason

    # 4. Empty ignored dir containing a hidden file MUST fail S5
    (wt / "empty-ignored" / "nested" / ".env").write_text("SECRET=1\n")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and "S5: non-allowlisted ignored file present" in reason
    (wt / "empty-ignored" / "nested" / ".env").unlink()

    # 5. Unrelated state/ dir MUST fail S5
    (wt / "state").mkdir()
    (wt / "state" / "important.db").write_text("data")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: state/"
    shutil.rmtree(wt / "state")

    # 6. Non-root sub/.claude/state/ MUST fail S5
    (wt / "sub" / ".claude" / "state").mkdir(parents=True)
    (wt / "sub" / ".claude" / "state" / "secret.txt").write_text("secret")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and "sub/.claude/state/" in reason
    shutil.rmtree(wt / "sub")

    # 7. Prefix collision .claude/state-backup/ MUST fail S5
    (wt / ".claude" / "state-backup").mkdir(parents=True)
    (wt / ".claude" / "state-backup" / "foo.txt").write_text("keep")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and ".claude/state-backup/" in reason
    shutil.rmtree(wt / ".claude" / "state-backup")

    # 8. Sibling ignored file .claude/settings.local.json MUST fail S5
    (wt / ".claude" / "settings.local.json").write_text("{}")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and ".claude/settings.local.json" in reason
    (wt / ".claude" / "settings.local.json").unlink()

    # 9. Symlink inside .claude/state/ pointing to main repo state MUST fail S5
    main_claims = tmp_repo_with_release / ".claude" / "state" / "claims.json"
    (wt / ".claude" / "state" / "claims.json").symlink_to(main_claims)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and ".claude/state/" in reason
    (wt / ".claude" / "state" / "claims.json").unlink()

    # 10. .claude/state itself as a symlink to main/.claude/state MUST fail S5
    shutil.rmtree(wt / ".claude" / "state")
    (wt / ".claude" / "state").symlink_to(tmp_repo_with_release / ".claude" / "state")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and ".claude/state" in reason
    (wt / ".claude" / "state").unlink()

    # 11. Symlink inside empty-ignored dir MUST fail S5
    (wt / "empty-ignored" / "link").symlink_to(tmp_repo_with_release)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and "empty-ignored/" in reason
    (wt / "empty-ignored" / "link").unlink()

    # 12. Space-containing & non-ASCII ignored paths are reported unquoted via -z and fail S5
    (wt / "dir with space").mkdir()
    (wt / "dir with space" / "keep.txt").write_text("x")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: dir with space/"
    shutil.rmtree(wt / "dir with space")

    (wt / "โน้ต.txt").write_text("thai note")
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: โน้ต.txt"
    (wt / "โน้ต.txt").unlink()

    # Clean again -> removable
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert ok, reason


def test_s5_identical_to_main_file_dir_hardlink_and_adversarial_guards(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """S5: ignored files/dirs byte-identical to main checkout pass (incl. hardlinks);
    modified/missing-in-main/symlink/FIFO/self-repo/cap-breach entries fail closed."""
    repo = tmp_repo_with_release
    wt = _prepare_shipped_worktree(
        repo,
        fixed_owner,
        "S5 identical to main",
        (
            ".env\n"
            ".local.env\n"
            "atelier/art-forge/out/\n"
            "fifo.pipe\n"
        ),
    )

    # 1. Byte-identical .env and .local.env pass S5
    (repo / ".env").write_text("KEY=val\n")
    (wt / ".env").write_text("KEY=val\n")
    (repo / ".local.env").write_text("LOCAL=1\n")
    (wt / ".local.env").write_text("LOCAL=1\n")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason

    # 2. Hardlinked .env (nlink >= 2) passes S5
    (wt / ".env").unlink()
    os.link(repo / ".env", wt / ".env")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason
    (wt / ".env").unlink()
    (wt / ".env").write_text("KEY=val\n")

    # 3. Ignored dir whose files are byte-identical subset of main (+ empty subdir) passes S5
    (repo / "atelier" / "art-forge" / "out" / "control").mkdir(parents=True)
    (repo / "atelier" / "art-forge" / "out" / "control" / "a.png").write_bytes(b"\x89PNG\x01\x02")
    (repo / "atelier" / "art-forge" / "out" / "control" / "extra_in_main.png").write_bytes(b"main-only")
    (wt / "atelier" / "art-forge" / "out" / "control").mkdir(parents=True)
    (wt / "atelier" / "art-forge" / "out" / "control" / "a.png").write_bytes(b"\x89PNG\x01\x02")
    (wt / "atelier" / "art-forge" / "out" / "empty_sub").mkdir()
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason

    # 4. Modified by 1 byte in wt MUST fail S5
    (wt / ".env").write_text("KEY=vaL\n")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: .env"
    (wt / ".env").write_text("KEY=val\n")

    # 5. Missing in main MUST fail S5
    (repo / ".local.env").unlink()
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: .local.env"
    (repo / ".local.env").write_text("LOCAL=1\n")

    # 6. Extra file in ignored dir missing in main MUST fail S5
    (wt / "atelier" / "art-forge" / "out" / "control" / "new.png").write_bytes(b"new")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: atelier/art-forge/out/"
    (wt / "atelier" / "art-forge" / "out" / "control" / "new.png").unlink()

    # 7. Symlinked .env in wt pointing to main .env MUST fail S5
    (wt / ".env").unlink()
    (wt / ".env").symlink_to(repo / ".env")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: .env"
    (wt / ".env").unlink()
    (wt / ".env").write_text("KEY=val\n")

    # 8. Main .env is a symlink MUST fail S5
    real_env = repo / ".env.real"
    real_env.write_text("KEY=val\n")
    (repo / ".env").unlink()
    (repo / ".env").symlink_to(real_env)
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: .env"
    (repo / ".env").unlink()
    real_env.rename(repo / ".env")

    # 9. FIFO (direct O_NONBLOCK path + inside ignored dir via scandir) MUST fail closed without hanging
    os.mkfifo(wt / "fifo.pipe")
    os.mkfifo(repo / "fifo.pipe")
    assert worktree_gc._files_byte_identical(wt / "fifo.pipe", repo / "fifo.pipe") == (False, 0)
    assert worktree_gc.is_ignored_entry_allowlisted(wt, "fifo.pipe", repo=repo) is False
    (wt / "fifo.pipe").unlink()
    (repo / "fifo.pipe").unlink()

    os.mkfifo(wt / "atelier" / "art-forge" / "out" / "control" / "fifo.pipe")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason == "S5: non-allowlisted ignored file present: atelier/art-forge/out/"
    (wt / "atelier" / "art-forge" / "out" / "control" / "fifo.pipe").unlink()

    # 10. Direct repo == wt self-comparison MUST fail closed
    assert worktree_gc.is_ignored_entry_allowlisted(wt, ".env", repo=wt) is False

    # 11. Size, total-bytes, file-count, entry-count, and depth caps MUST fail closed
    with monkeypatch.context() as mp:
        mp.setattr(worktree_gc, "IDENTICAL_MAX_FILE_BYTES", 4)
        ok, reason = removable(repo, wt, skip_liveness=True)
        assert not ok and ".env" in reason

    with monkeypatch.context() as mp:
        mp.setattr(worktree_gc, "IDENTICAL_MAX_TOTAL_BYTES", 4)
        ok, reason = removable(repo, wt, skip_liveness=True)
        assert not ok and "atelier/art-forge/out/" in reason

    with monkeypatch.context() as mp:
        mp.setattr(worktree_gc, "IDENTICAL_MAX_DIR_FILES", 0)
        ok, reason = removable(repo, wt, skip_liveness=True)
        assert not ok and "atelier/art-forge/out/" in reason

    with monkeypatch.context() as mp:
        mp.setattr(worktree_gc, "IDENTICAL_MAX_DIR_ENTRIES", 1)
        ok, reason = removable(repo, wt, skip_liveness=True)
        assert not ok and "atelier/art-forge/out/" in reason

    with monkeypatch.context() as mp:
        mp.setattr(worktree_gc, "IDENTICAL_MAX_DIR_DEPTH", 0)
        ok, reason = removable(repo, wt, skip_liveness=True)
        assert not ok and "atelier/art-forge/out/" in reason

    # Back to clean caps -> removable
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason


def _fake_lsof(monkeypatch, stdout: str = "", returncode: int = 0, exc: Exception | None = None):
    def fake_run(cmd, **kwargs):
        assert cmd[0] == "lsof"
        if exc:
            raise exc
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")
    monkeypatch.setattr(worktree_gc.subprocess, "run", fake_run)


def _rec(pid: int, ppid: int, cwd: str) -> str:
    return f"p{pid}\nR{ppid}\nfcwd\nn{cwd}\n"


def test_lsof_ignores_self_and_parent_but_not_grandparent_by_default(tmp_path: Path, monkeypatch):
    """gc run from a shell inside the worktree must keep it: the shell is a live session."""
    wt = tmp_path.resolve() / "wt"
    me, parent, grand = os.getpid(), os.getppid(), 999_991
    selfish = _rec(me, parent, str(wt)) + _rec(parent, grand, f"{wt}/sub") + _rec(1, 0, "/")
    _fake_lsof(monkeypatch, selfish + _rec(grand, 1, "/elsewhere"))
    assert has_running_process_in(wt) is False
    _fake_lsof(monkeypatch, selfish + _rec(grand, 1, str(wt)))
    assert has_running_process_in(wt) is True


def test_lsof_exclude_ancestors_skips_whole_chain_only(tmp_path: Path, monkeypatch):
    wt = tmp_path.resolve() / "wt"
    me, parent, grand, great = os.getpid(), os.getppid(), 999_991, 999_990
    chain = (_rec(me, parent, str(wt)) + _rec(parent, grand, f"{wt}/sub")
             + _rec(grand, great, str(wt)) + _rec(great, 1, str(wt)) + _rec(1, 0, "/"))
    _fake_lsof(monkeypatch, chain)
    assert has_running_process_in(wt, exclude_ancestors=True) is False
    _fake_lsof(monkeypatch, chain + _rec(999_989, great, str(wt)))
    assert has_running_process_in(wt, exclude_ancestors=True) is True


def test_lsof_detects_other_process_in_worktree_or_subdir(tmp_path: Path, monkeypatch):
    wt = tmp_path.resolve() / "wt"
    base = _rec(os.getpid(), os.getppid(), "/")
    _fake_lsof(monkeypatch, base + _rec(999_992, 1, str(wt)))
    assert has_running_process_in(wt) is True
    _fake_lsof(monkeypatch, base + _rec(999_993, 1, f"{wt}/a/b"))
    assert has_running_process_in(wt) is True


def test_lsof_ignores_sibling_path_with_shared_prefix(tmp_path: Path, monkeypatch):
    wt = tmp_path.resolve() / "wt"
    _fake_lsof(monkeypatch, _rec(999_994, 1, f"{wt}-other") + _rec(999_995, 1, str(tmp_path.resolve())))
    assert has_running_process_in(wt) is False


@pytest.mark.parametrize("kwargs", [
    {"exc": FileNotFoundError("lsof")},
    {"exc": subprocess.TimeoutExpired("lsof", 5)},
    {"returncode": 1, "stdout": ""},
    {"returncode": 1, "stdout": "p1\nR0\nfcwd\nn/\n"},
    {"returncode": 0, "stdout": ""},
    {"returncode": 0, "stdout": "pnot-a-pid\nfcwd\nn/\n"},
])
def test_lsof_fails_closed(tmp_path: Path, monkeypatch, kwargs):
    _fake_lsof(monkeypatch, **kwargs)
    assert has_running_process_in(tmp_path / "wt") is True


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_lsof_real_process_in_worktree(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "sub").mkdir(parents=True)
    assert has_running_process_in(wt) is False
    proc = subprocess.Popen(["sleep", "30"], cwd=wt / "sub")
    try:
        assert has_running_process_in(wt) is True
    finally:
        proc.kill()
        proc.wait()
    assert has_running_process_in(wt) is False


def _dirty_shipped(repo: Path, owner: str) -> Path:
    from tests.test_gc_worktrees import _setup_shipped_worktree
    _, wt = _setup_shipped_worktree(repo, owner)
    (wt / "scratch.txt").write_text("dirty")
    return wt


@pytest.mark.parametrize("op", ["MERGE_HEAD", "REBASE_HEAD", "REVERT_HEAD", "rebase-apply/", "rebase-merge/", "sequencer/"])
def test_dirty_worktree_reports_in_progress_op_not_s4(tmp_repo_with_release: Path, fixed_owner: str, op):
    """S6 must win over S4, so --force (which overrides S4) can never bypass it."""
    wt = _dirty_shipped(tmp_repo_with_release, fixed_owner)
    gitdir = Path(subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=wt, text=True).strip())
    if op.endswith("/"):
        op = op.rstrip("/")
        (gitdir / op).mkdir()
    else:
        (gitdir / op).write_text("0" * 40)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert reason == f"S6: git operation in progress ({op} exists)"


def test_dirty_worktree_reports_detached_head_not_s4(tmp_repo_with_release: Path, fixed_owner: str):
    wt = _dirty_shipped(tmp_repo_with_release, fixed_owner)
    subprocess.run(["git", "checkout", "-q", "--detach"], cwd=wt, check=True)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert not ok
    assert reason == "S8: worktree has detached HEAD"


@pytest.mark.parametrize("busy, expected", [("process", worktree_gc.L1_REASON), ("container", worktree_gc.L2_REASON)])
def test_dirty_worktree_reports_liveness_not_s4(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, busy, expected):
    wt = _dirty_shipped(tmp_repo_with_release, fixed_owner)
    monkeypatch.setattr(worktree_gc, "has_running_process_in", lambda p, **kw: busy == "process")
    monkeypatch.setattr(worktree_gc, "is_container_mounting", lambda p: busy == "container")
    assert removable(tmp_repo_with_release, wt, idle_window_hours=0) == (False, expected)
    assert removable(tmp_repo_with_release, wt, skip_liveness=True)[1].startswith("S4:")


def _fake_docker(monkeypatch, ps=(0, "", ""), inspect=(0, "", "")):
    def fake_run(cmd, **kwargs):
        assert cmd[0] == "docker"
        res = ps if cmd[1] == "ps" else inspect
        if isinstance(res, BaseException):
            raise res
        return subprocess.CompletedProcess(cmd, res[0], stdout=res[1], stderr=res[2])
    monkeypatch.setattr(worktree_gc.subprocess, "run", fake_run)


@pytest.mark.parametrize("ps, inspect", [
    (subprocess.TimeoutExpired("docker", 5), None),
    (RuntimeError("boom"), None),
    (PermissionError("docker"), None),
    ((1, "", "permission denied while trying to connect to the Docker daemon socket"), None),
    ((0, "abc\n", ""), subprocess.TimeoutExpired("docker", 5)),
    ((0, "abc\n", ""), (1, "", "Error response from daemon: boom")),
])
def test_container_check_fails_closed(tmp_path: Path, monkeypatch, capsys, ps, inspect):
    _fake_docker(monkeypatch, ps=ps, inspect=inspect)
    assert worktree_gc.is_container_mounting(tmp_path / "wt") is True
    assert "docker check failed" in capsys.readouterr().err


@pytest.mark.parametrize("ps", [
    FileNotFoundError("docker"),
    (1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"),
    (1, "", "failed to connect to the docker API at unix:///x.sock; check if the path is correct and if the daemon is running"),
    (0, "\n", ""),
])
def test_container_check_no_docker_or_daemon_down_is_not_mounted(tmp_path: Path, monkeypatch, capsys, ps):
    _fake_docker(monkeypatch, ps=ps)
    assert worktree_gc.is_container_mounting(tmp_path / "wt") is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("mount, hit", [
    ("{wt}/sub", True),
    ("{wt}", True),
    ("{parent}", True),
    ("/", False),
    ("{wt}-other", False),
    ("/elsewhere", False),
])
def test_container_check_matches_worktree_its_subdirs_and_parents(tmp_path: Path, monkeypatch, mount, hit):
    wt = tmp_path.resolve() / "My Projects" / "wt"
    src = mount.format(wt=wt, parent=wt.parent)
    _fake_docker(monkeypatch, ps=(0, "a b\n", ""), inspect=(0, f"/x\n{src}\n\n", ""))
    assert worktree_gc.is_container_mounting(wt) is hit


def test_container_exiting_between_ps_and_inspect_still_parses_the_rest(tmp_path: Path, monkeypatch, capsys):
    wt = tmp_path.resolve() / "wt"
    _fake_docker(monkeypatch, ps=(0, "a b\n", ""), inspect=(1, f"{wt}\n", "Error: No such object: b\n"))
    assert worktree_gc.is_container_mounting(wt) is True
    _fake_docker(monkeypatch, ps=(0, "a b\n", ""), inspect=(1, "/x\n", "Error: No such object: b\n"))
    assert worktree_gc.is_container_mounting(wt) is False
    assert capsys.readouterr().err == ""


def test_dirty_locked_worktree_reports_s7_not_s4(tmp_repo_with_release: Path, fixed_owner: str):
    wt = _dirty_shipped(tmp_repo_with_release, fixed_owner)
    subprocess.run(["git", "worktree", "lock", str(wt)], cwd=tmp_repo_with_release, check=True)
    ok, reason = removable(tmp_repo_with_release, wt, skip_liveness=True)
    assert (ok, reason) == (False, "S7: worktree is locked (pinned by user/system)")


def test_lock_check_fails_closed(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(worktree_gc, "git_run", lambda *a, **kw: subprocess.CompletedProcess(a, 128, "", "fatal"))
    assert worktree_gc.is_worktree_locked(tmp_path, tmp_path / "wt") is True
    assert "lock check failed" in capsys.readouterr().err


def test_identical_caps_stay_16_and_64_mib():
    assert worktree_gc.IDENTICAL_MAX_FILE_BYTES == 16 * 1024 * 1024
    assert worktree_gc.IDENTICAL_MAX_TOTAL_BYTES == 64 * 1024 * 1024


def test_s5_unique_secrets_release_only_and_oversized_files_fail_closed(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """AC-1: a 1-byte diff, a file missing in main, a file that matches only _release,
    or an identical file over 16 MiB all keep the worktree."""
    repo = tmp_repo_with_release
    names = (".local.env", ".env", "Local.xcconfig", ".npmrc", "big.bin")
    wt = _prepare_shipped_worktree(repo, fixed_owner, "S5 AC-1", "\n".join(names) + "\n")
    rel_wt = repo / ".claude" / "worktrees" / "_release"
    for name in names[:4]:
        (repo / name).write_text(f"{name}=1\n")
        (wt / name).write_text(f"{name}=1\n")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason

    for name in names[:4]:
        (wt / name).write_text(f"{name}=2\n")
        assert removable(repo, wt, skip_liveness=True) == (False, f"S5: non-allowlisted ignored file present: {name}")
        (wt / name).write_text(f"{name}=1\n")

        (repo / name).unlink()
        (rel_wt / name).write_text(f"{name}=1\n")
        assert removable(repo, wt, skip_liveness=True) == (False, f"S5: non-allowlisted ignored file present: {name}")
        (rel_wt / name).unlink()
        (repo / name).write_text(f"{name}=1\n")

    big = b"\0" * (16 * 1024 * 1024 + 1)
    (repo / "big.bin").write_bytes(big)
    (wt / "big.bin").write_bytes(big)
    assert removable(repo, wt, skip_liveness=True) == (False, "S5: non-allowlisted ignored file present: big.bin")


def _ext(tmp_path: Path) -> Path:
    ext = tmp_path / "ext"
    ext.mkdir(exist_ok=True)
    (ext / "data").write_text("outside\n")
    return ext


@pytest.mark.parametrize("rel", ["node_modules", ".venv", ".docker-data", "graft", "AGENTS.md"])
def test_s5_symlinked_allowlist_entry_fails_closed(tmp_path: Path, rel):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / rel).symlink_to(_ext(tmp_path))
    assert worktree_gc.is_ignored_entry_allowlisted(wt, rel) is False
    assert worktree_gc.is_ignored_entry_allowlisted(wt, rel + "/") is False


def test_s5_allowlist_entry_under_symlinked_parent_fails_closed(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "apps").mkdir(parents=True)
    ext = _ext(tmp_path)
    (ext / "node_modules").mkdir()
    (wt / "apps" / "web").symlink_to(ext)
    assert worktree_gc.is_ignored_entry_allowlisted(wt, "apps/web/node_modules/") is False


@pytest.mark.parametrize("rel", [".docker-data", ".claude/state"])
def test_s5_internal_symlink_in_state_dirs_fails_closed(tmp_path: Path, rel):
    wt = tmp_path / "wt"
    (wt / rel / "db").mkdir(parents=True)
    (wt / rel / "db" / "pg.data").write_text("rows\n")
    assert worktree_gc.is_ignored_entry_allowlisted(wt, rel + "/") is True
    (wt / rel / "db" / "link").symlink_to(_ext(tmp_path))
    assert worktree_gc.is_ignored_entry_allowlisted(wt, rel + "/") is False


def test_s5_real_pnpm_node_modules_and_venv_with_internal_symlinks_pass(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "node_modules" / ".pnpm" / "pkg@1.0.0" / "node_modules" / "pkg").mkdir(parents=True)
    (wt / "node_modules" / "pkg").symlink_to(".pnpm/pkg@1.0.0/node_modules/pkg")
    (wt / "apps" / "web" / "node_modules").mkdir(parents=True)
    (wt / "apps" / "web" / "node_modules" / "pkg").symlink_to(wt / "node_modules" / "pkg")
    (wt / ".venv" / "bin").mkdir(parents=True)
    (wt / ".venv" / "bin" / "python").symlink_to("/usr/bin/python3")
    for rel in ("node_modules/", "apps/web/node_modules/", ".venv/"):
        assert worktree_gc.is_ignored_entry_allowlisted(wt, rel) is True, rel


def test_contained_path_rejects_special_files_traversal_and_self(tmp_path: Path):
    wt = tmp_path / "wt"
    wt.mkdir()
    os.mkfifo(wt / "pipe")
    (wt / "f").write_text("x")
    assert worktree_gc._contained_non_symlink_path(wt, "pipe") == wt / "pipe"
    assert worktree_gc._contained_non_symlink_path(wt, "missing") is None
    assert worktree_gc._contained_non_symlink_path(wt, "../wt/f") is None
    assert worktree_gc._contained_non_symlink_path(wt, "f/child") is None
    assert worktree_gc._contained_files_identical(wt, wt, ("pipe",)) == (False, 0)
    (wt / "sub").symlink_to(tmp_path)
    with pytest.raises(OSError):
        worktree_gc._open_beneath(wt, ("sub", "wt", "f"))
    assert worktree_gc._tree_identical_to_repo(wt, wt, "f") is False


def test_s5_docker_data_passes_only_when_real_and_symlink_free(tmp_repo_with_release: Path, fixed_owner: str):
    """AC-4 (S5 half): a real .docker-data/ in a clean shipped worktree is regenerable."""
    repo = tmp_repo_with_release
    wt = _prepare_shipped_worktree(repo, fixed_owner, "S5 docker-data", "/.docker-data\n")
    (wt / ".docker-data" / "pg").mkdir(parents=True)
    (wt / ".docker-data" / "pg" / "base.dat").write_bytes(b"\x00\x01")
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason

    (wt / ".docker-data" / "pg" / "escape").symlink_to(repo)
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert not ok and reason.startswith("S5:") and ".docker-data" in reason
    (wt / ".docker-data" / "pg" / "escape").unlink()

    (wt / "scratch.txt").write_text("dirty")
    assert removable(repo, wt, skip_liveness=True)[1].startswith("S4:")


def test_l2_queries_stopped_containers_too(tmp_path: Path, monkeypatch):
    """AC-4 (L2 half): a stopped container (listed only by `docker ps -a`) still blocks."""
    wt = tmp_path / "wt"
    (wt / ".docker-data").mkdir(parents=True)
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        if cmd[1] == "ps":
            return subprocess.CompletedProcess(cmd, 0, stdout="stopped1\n" if "-a" in cmd else "", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{(wt / '.docker-data').resolve()}\n", stderr="")

    monkeypatch.setattr(worktree_gc.subprocess, "run", fake_run)
    assert worktree_gc.is_container_mounting(wt) is True
    assert seen[0] == ["docker", "ps", "-a", "-q"]


@pytest.mark.parametrize("ps", [
    FileNotFoundError("docker"),
    (1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"),
])
def test_docker_down_or_missing_keeps_worktree_with_docker_data(tmp_path: Path, monkeypatch, ps):
    """Docker off hides the stopped container that owns .docker-data, so L2 fails closed."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _fake_docker(monkeypatch, ps=ps)
    assert worktree_gc.is_container_mounting(wt) is False
    (wt / ".docker-data").mkdir()
    assert worktree_gc.is_container_mounting(wt) is True


def test_s5_docker_data_under_another_allowlisted_dir_still_needs_no_symlink(tmp_path: Path):
    wt = tmp_path / "wt"
    (wt / "build" / ".docker-data").mkdir(parents=True)
    assert worktree_gc.is_ignored_entry_allowlisted(wt, "build/.docker-data/") is True
    (wt / "build" / ".docker-data" / "link").symlink_to(_ext(tmp_path))
    assert worktree_gc.is_ignored_entry_allowlisted(wt, "build/.docker-data/") is False


def test_l3_unreadable_gitdir_counts_as_recent(tmp_path: Path):
    import time
    if os.geteuid() == 0:
        pytest.skip("root ignores directory modes")
    wt, gitdir = tmp_path / "wt", tmp_path / "gitdir"
    (gitdir / "locked").mkdir(parents=True)
    old = time.time() - 48 * 3600
    for p in (wt, gitdir / "locked", gitdir):
        p.mkdir(exist_ok=True)
        os.utime(p, (old, old))
    assert worktree_gc.is_modified_recently(wt, gitdir, 3600) is False
    (gitdir / "locked").chmod(0)
    try:
        assert worktree_gc.is_modified_recently(wt, gitdir, 3600) is True
    finally:
        (gitdir / "locked").chmod(0o755)


# ── S5: gitignored native executables pass; third_party/ stays fail-closed ─────

from tests.test_git_ops import _MACHO, _elf, _fat, _macho  # noqa: E402

_CLASS = b"\xca\xfe\xba\xbe\x00\x00\x00\x34" + b"\0" * 56


def _write(path: Path, data: bytes, mode: int = 0o755) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


@pytest.mark.parametrize("name, data", [
    ("app", _MACHO),
    ("app-big", _MACHO + b"\0" * (17 * 1024 * 1024)),
    ("universal", _fat(_MACHO)),
    ("go-bin", _elf(2)),
    ("pie", _elf(3)),
])
def test_s5_allows_ignored_native_executable_files(tmp_path: Path, name, data):
    wt = tmp_path / "wt"
    _write(wt / "cmd" / name, data)
    assert worktree_gc.is_ignored_entry_allowlisted(wt, f"cmd/{name}") is True


def test_s5_native_binary_allowlist_refuses_everything_else(tmp_path: Path):
    wt = tmp_path / "wt"
    ext = _ext(tmp_path)
    _write(ext / "app", _MACHO)
    _write(wt / "real-app", _MACHO)
    (wt / "link-app").symlink_to(ext / "app")
    (wt / "link-to-own").symlink_to("real-app")
    (wt / "linkdir").symlink_to(ext)
    for name, data, mode in [
        ("lib.dylib", _macho(6), 0o755), ("libgd.so", _elf(3), 0o755), ("obj.o", _macho(1), 0o644),
        ("Foo.class", _CLASS, 0o755), ("run.sh", b"#!/bin/sh\necho hi\n", 0o755),
        (".env", b"KEY=1\n", 0o600), ("pie-noexec", _elf(3), 0o644),
    ]:
        _write(wt / name, data, mode)
        assert worktree_gc.is_ignored_entry_allowlisted(wt, name) is False, name
    os.mkfifo(wt / "fifo")
    _write(wt / "tools" / "app", _MACHO)
    for rel in ("link-app", "link-to-own", "linkdir/app", "fifo", "tools/", "real-app/", "../wt/real-app"):
        assert worktree_gc.is_ignored_entry_allowlisted(wt, rel) is False, rel


def test_s5_removable_with_rebuilt_root_binary_larger_than_cap(tmp_repo_with_release: Path, fixed_owner: str):
    """AC-3: `go build -o app .` in a feature leaves a >16 MiB binary that differs from main's."""
    repo = tmp_repo_with_release
    wt = _prepare_shipped_worktree(repo, fixed_owner, "S5 native binary", "/joy-companion\n")
    _write(repo / "joy-companion", _MACHO + b"\1" * 64)
    _write(wt / "joy-companion", _MACHO + b"\0" * (17 * 1024 * 1024))
    ok, reason = removable(repo, wt, skip_liveness=True)
    assert ok, reason


@pytest.mark.parametrize("make", ["kotlin", "symlink", "binary"])
def test_s5_third_party_stays_fail_closed(tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, make):
    """AC-2: third_party/rokid/ holds hand-edited, unsynced glasses Kotlin: never discarded."""
    repo = tmp_repo_with_release
    wt = _prepare_shipped_worktree(repo, fixed_owner, f"S5 third_party {make}", "/third_party/rokid/\n")
    rokid = wt / "third_party" / "rokid"
    rokid.mkdir(parents=True)
    if make == "kotlin":
        (rokid / "foo.kt").write_text("class Foo\n")
    elif make == "symlink":
        (rokid / "glasses").symlink_to(_ext(tmp_path))
    else:
        _write(rokid / "app", _MACHO)
    assert removable(repo, wt, skip_liveness=True) == (
        False, "S5: non-allowlisted ignored file present: third_party/rokid/")


def test_s5_third_party_binary_listed_file_by_file_stays_fail_closed(tmp_repo_with_release: Path, fixed_owner: str):
    """A file-level rule makes git list `third_party/protoc` itself: a vendored prebuilt is still kept."""
    repo = tmp_repo_with_release
    wt = _prepare_shipped_worktree(repo, fixed_owner, "S5 third_party file rule", "/third_party/*\n")
    _write(wt / "third_party" / "protoc", _MACHO)
    assert worktree_gc.is_ignored_entry_allowlisted(wt, "Third_Party/protoc") is False
    assert removable(repo, wt, skip_liveness=True) == (
        False, "S5: non-allowlisted ignored file present: third_party/protoc")


def test_list_running_processes_names_commands_and_resets_per_record(tmp_path: Path, monkeypatch):
    wt = tmp_path.resolve() / "wt"
    out = (f"p999001\ncssostub\nR1\nfcwd\nn{wt}\n"
           f"p999003\nR1\nfcwd\nn{wt}/sub\n"
           f"p999002\ncapi\nR1\nfcwd\nn{wt}\n"
           f"p999004\ncelse\nR1\nfcwd\nn{wt}-other\n")
    _fake_lsof(monkeypatch, out)
    assert worktree_gc.list_running_processes_in(wt) == [(999001, "ssostub"), (999002, "api"), (999003, "")]
    assert has_running_process_in(wt) is True
    _fake_lsof(monkeypatch, f"p999004\ncelse\nR1\nfcwd\nn{wt}-other\n")
    assert worktree_gc.list_running_processes_in(wt) == []
    assert has_running_process_in(wt) is False


@pytest.mark.parametrize("kwargs", [
    {"exc": FileNotFoundError("lsof")},
    {"returncode": 1, "stdout": "p1\ncinit\nR0\nfcwd\nn/\n"},
    {"returncode": 0, "stdout": ""},
])
def test_list_running_processes_fails_closed_with_none(tmp_path: Path, monkeypatch, kwargs):
    _fake_lsof(monkeypatch, **kwargs)
    assert worktree_gc.list_running_processes_in(tmp_path / "wt") is None


def test_liveness_refusal_keeps_exact_l1_reason_via_has_running_process_in(tmp_path: Path, monkeypatch):
    calls = []
    monkeypatch.setattr(worktree_gc, "has_running_process_in", lambda p, **kw: calls.append(kw) or True)
    assert worktree_gc.L1_REASON == "L1: an active process has its current working directory inside worktree"
    assert worktree_gc.liveness_refusal(tmp_path, exclude_ancestors=True) == worktree_gc.L1_REASON
    assert calls == [{"exclude_ancestors": True}]
