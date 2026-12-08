"""Tests for stale claim pruning and duplicate worktree reconciliation during claim & ship."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.init_work_new_release import new_release
from scripts.init_work_refined_backlog import claim_feature
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.ship_current_work_to_release import ship_current_work


def _setup_features(repo: Path, titles: list[str]) -> list[dict]:
    new_release(repo, version="1.1")
    feats = []
    for title in titles:
        idea = new_idea(repo, title=title)
        feats.append(promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True))
    return feats


def _set_catalog_status(repo: Path, feature_id: str, status: str) -> None:
    cat = repo / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feature_id:
            e["status"] = status
    cat.write_text(json.dumps(entries, indent=2) + "\n")
    subprocess.run(["git", "add", str(cat)], cwd=cat.parents[2], check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", f"test: set {feature_id}={status}"],
        cwd=cat.parents[2],
        check=True,
        capture_output=True,
    )


def _read_claims(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "state" / "claims.json").read_text())


def _write_claims(repo: Path, data: dict) -> None:
    p = repo / ".claude" / "state" / "claims.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n")


def _commit_file(wt: Path, name: str = "work.txt", content: str = "ok\n") -> str:
    (wt / name).write_text(content)
    subprocess.run(["git", "add", name], cwd=wt, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", f"add {name}"], cwd=wt, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True
    ).stdout.strip()


def _add_duplicate_worktree(repo: Path, name: str, branch: str, base: str = "main") -> Path:
    dup = repo / ".claude" / "worktrees" / name
    dup.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(dup), base],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return dup


def test_claim_reconciles_stale_shipped_promoted_and_missing_worktree_claims(
    tmp_repo_with_release: Path, fixed_owner: str
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["One", "Two", "Three", "Four", "Five"])
    c1 = claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    c2 = claim_feature(repo, feats[1]["id"], owner=fixed_owner)
    c3 = claim_feature(repo, feats[2]["id"], owner=fixed_owner)

    _set_catalog_status(repo, feats[0]["id"], "shipped")
    _set_catalog_status(repo, feats[1]["id"], "promoted")
    shutil.rmtree(Path(c3["worktree"]))

    c4 = claim_feature(repo, feats[3]["id"], owner=fixed_owner)
    assert Path(c4["worktree"]).is_dir()

    claims = _read_claims(repo)
    assert feats[0]["id"] not in claims, "shipped feature claim must be pruned"
    assert feats[1]["id"] not in claims, "promoted feature claim must be pruned"
    assert feats[2]["id"] not in claims, "claim with missing worktree must be pruned"
    assert feats[3]["id"] in claims, "newly claimed feature must remain"
    assert Path(c1["worktree"]).is_dir()
    assert Path(c2["worktree"]).is_dir()


def test_ship_reconciles_stale_claims_including_just_shipped_feature(
    tmp_repo_with_release: Path, fixed_owner: str
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta", "Gamma"])
    c1 = claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    c2 = claim_feature(repo, feats[1]["id"], owner=fixed_owner)
    c3 = claim_feature(repo, feats[2]["id"], owner=fixed_owner)

    _set_catalog_status(repo, feats[1]["id"], "promoted")
    shutil.rmtree(Path(c3["worktree"]))

    wt1 = Path(c1["worktree"])
    _commit_file(wt1)
    ship_current_work(wt1, teardown=False)

    claims = _read_claims(repo)
    assert feats[0]["id"] not in claims, "just-shipped feature claim must be pruned"
    assert feats[1]["id"] not in claims, "promoted feature claim must be pruned"
    assert feats[2]["id"] not in claims, "missing-worktree claim must be pruned"


def test_claim_auto_prunes_clean_merged_duplicate_worktree(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    c1 = claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-old-copy", "dup/clean-merged", base="main")
    assert dup.is_dir()

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert not dup.exists(), "clean merged duplicate worktree must be auto-pruned"
    assert Path(c1["worktree"]).is_dir(), "canonical claimed worktree must be kept"
    assert feats[0]["id"] in capsys.readouterr().err


def test_claim_keeps_dirty_duplicate_worktree_and_warns(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-dirty-copy", "dup/dirty", base="main")
    (dup / "uncommitted.txt").write_text("wip\n")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert dup.is_dir(), "dirty duplicate worktree must NOT be deleted"
    err = capsys.readouterr().err
    assert dup.name in err
    assert "uncommitted" in err.lower() or "dirty" in err.lower()


def test_claim_keeps_unmerged_duplicate_worktree_and_warns(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-unmerged-copy", "dup/unmerged", base="main")
    _commit_file(dup, "unmerged.txt", "only here\n")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert dup.is_dir(), "unmerged duplicate worktree must NOT be deleted"
    err = capsys.readouterr().err
    assert dup.name in err
    assert "unmerged" in err.lower()


def test_claim_keeps_duplicate_worktree_owned_by_active_session_and_warns(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-other-session", "dup/other-sess", base="main")
    gitdir = repo / ".git" / "worktrees" / dup.name
    (gitdir / "working-feature.json").write_text(
        json.dumps({"feature": feats[0]["id"], "owner": "another-owner", "session_id": "sess-other-99"})
    )

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert dup.is_dir(), "duplicate worktree owned by another active session must NOT be deleted"
    err = capsys.readouterr().err
    assert dup.name in err
    assert "session" in err.lower()


def test_claim_keeps_duplicate_worktree_with_running_process_and_warns(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
) -> None:
    from lib import reconcile

    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-live-proc", "dup/live-proc", base="main")
    monkeypatch.setattr(reconcile, "has_running_process_in", lambda p: p.resolve() == dup.resolve())

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert dup.is_dir(), "duplicate worktree with active process cwd must NOT be deleted"
    err = capsys.readouterr().err
    assert dup.name in err
    assert "active" in err.lower() or "session" in err.lower() or "process" in err.lower()


def test_ship_auto_prunes_clean_duplicate_merged_into_release_and_keeps_dirty(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    c1 = claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    wt1 = Path(c1["worktree"])
    _commit_file(wt1, "alpha.txt", "ship me\n")

    clean_dup = _add_duplicate_worktree(
        repo, f"{feats[0]['id']}-clean-dup", "dup/ship-clean", base="release/1.1"
    )
    dirty_dup = _add_duplicate_worktree(
        repo, f"{feats[0]['id']}-dirty-dup", "dup/ship-dirty", base="release/1.1"
    )
    (dirty_dup / "notes.txt").write_text("do not lose\n")

    ship_current_work(wt1, teardown=False)

    assert not clean_dup.exists(), "clean duplicate merged into release/* must be pruned during ship"
    assert dirty_dup.is_dir(), "dirty duplicate must be preserved during ship"
    assert wt1.is_dir(), "active shipped worktree stays when teardown=False"
    err = capsys.readouterr().err
    assert dirty_dup.name in err


def test_reconcile_ignores_prunable_missing_worktree_and_missing_dot_git(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    c1 = claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    prunable_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-gone", "dup/gone", base="main")
    shutil.rmtree(prunable_dup)

    no_git_dir = repo / ".claude" / "worktrees" / f"{feats[0]['id']}-plain-dir"
    no_git_dir.mkdir(parents=True)
    (no_git_dir / "keep.txt").write_text("not a git worktree\n")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert Path(c1["worktree"]).is_dir()
    assert no_git_dir.is_dir()
    assert no_git_dir.name in capsys.readouterr().err


def test_reconcile_protects_inflight_reopen_claim_and_reopened_marker(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    from datetime import datetime, timezone

    repo = tmp_repo_with_release
    feats = _setup_features(repo, ["Alpha", "Beta"])
    _set_catalog_status(repo, feats[0]["id"], "shipped")

    reopen_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-reopen-a", "dup/reopen-a", base="main")
    reopen_b = _add_duplicate_worktree(repo, f"{feats[0]['id']}-reopen-b", "dup/reopen-b", base="main")
    gitdir_a = repo / ".git" / "worktrees" / reopen_dup.name
    (gitdir_a / "working-feature.json").write_text(
        json.dumps(
            {
                "feature": feats[0]["id"],
                "owner": "other-owner",
                "session_id": "sess-reopen-other",
                "reopened": True,
            }
        )
    )
    _write_claims(
        repo,
        {
            feats[0]["id"]: {
                "owner": "other-owner",
                "worktree": str(repo / ".claude" / "worktrees" / f"{feats[0]['id']}-not-created-yet"),
                "claimed_at": datetime.now(timezone.utc).isoformat(),
                "session_id": "sess-reopen-other",
                "reopened": True,
            }
        },
    )

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    claims = _read_claims(repo)
    assert feats[0]["id"] in claims, "fresh in-flight --reopen claim must not be pruned"
    assert reopen_dup.is_dir(), "worktree with active foreign --reopen marker must not be pruned"
    assert reopen_b.is_dir() or reopen_dup.is_dir()
    _ = capsys.readouterr()


def test_rejected_claim_does_not_prune_worktrees(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
) -> None:
    from scripts.init_work_refined_backlog import WipLimitError

    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-extra", "dup/wip-blocked", base="main")

    with pytest.raises(WipLimitError):
        claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert dup.is_dir(), "rejected claim must not mutate worktrees"


def test_claim_keeps_duplicate_worktree_with_non_allowlisted_ignored_file_and_warns(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    (repo / ".gitignore").write_text(".env.local\n.pytest_cache/\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "add gitignore"], cwd=repo, check=True, capture_output=True)

    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)

    keep_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-env-dup", "dup/env", base="main")
    (keep_dup / ".env.local").write_text("SECRET=1\n")

    prune_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-cache-dup", "dup/cache", base="main")
    (prune_dup / ".pytest_cache").mkdir()
    (prune_dup / ".pytest_cache" / "state").write_text("cached\n")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert keep_dup.is_dir(), "duplicate with non-allowlisted ignored file (.env.local) must NOT be deleted"
    assert not prune_dup.exists(), "duplicate with only allowlisted ignored cache may be pruned"
    err = capsys.readouterr().err
    assert keep_dup.name in err
    assert ".env.local" in err


def test_claim_reconcile_prunes_claude_state_and_empty_dir_but_keeps_symlinked_state(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    (repo / ".gitignore").write_text(".claude/state\nempty-ignored/\n")
    subprocess.run(["git", "rm", "-q", "-r", "--cached", "--ignore-unmatch", ".claude/state"], cwd=repo, check=True)
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "add gitignore"], cwd=repo, check=True, capture_output=True)

    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)

    prune_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-state-dup", "dup/state", base="main")
    (prune_dup / ".claude" / "state").mkdir(parents=True, exist_ok=True)
    (prune_dup / ".claude" / "state" / "runtime-perf-report.json").write_text("{}\n")
    (prune_dup / "empty-ignored").mkdir()

    symlink_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-symlink-dup", "dup/symlink", base="main")
    (symlink_dup / ".claude").mkdir(parents=True, exist_ok=True)
    (symlink_dup / ".claude" / "state").symlink_to(repo / ".claude" / "state")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert not prune_dup.exists(), "duplicate with real .claude/state and empty ignored dir may be pruned"
    assert symlink_dup.is_dir(), "duplicate with symlinked .claude/state must NOT be deleted"
    err = capsys.readouterr().err
    assert "non-allowlisted ignored file present: .claude/state" in err


def test_claim_reconcile_prunes_identical_env_duplicate_and_keeps_modified_env(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
) -> None:
    repo = tmp_repo_with_release
    (repo / ".gitignore").write_text(".env\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "add gitignore"], cwd=repo, check=True, capture_output=True)
    (repo / ".env").write_text("API=root\n")

    feats = _setup_features(repo, ["Alpha", "Beta"])
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)

    same_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-same-env", "dup/same-env", base="main")
    (same_dup / ".env").write_text("API=root\n")

    diff_dup = _add_duplicate_worktree(repo, f"{feats[0]['id']}-diff-env", "dup/diff-env", base="main")
    (diff_dup / ".env").write_text("API=modified-in-wt\n")

    claim_feature(repo, feats[1]["id"], owner=fixed_owner)

    assert not same_dup.exists(), "duplicate with byte-identical .env copy from main may be pruned"
    assert diff_dup.is_dir(), "duplicate with modified .env must NOT be deleted"
    err = capsys.readouterr().err
    assert diff_dup.name in err
    assert ".env" in err
