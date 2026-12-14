"""ship_current_work_to_release: Gate 1 + merge feat → release."""
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scripts.epic import epic_fanout, epic_open
from scripts.init_work_new_release import new_release
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.init_work_refined_backlog import claim_feature
from lib.worktree_gc import L1_REASON
from lib import worktree_gc
import scripts.ship_current_work_to_release as ship_mod
from scripts.ship_current_work_to_release import (
    ship_current_work, teardown_worktree, DirtyTreeError, GateFailedError, NotInFeatureWorktreeError,
)
from tests._helpers import full_heavy_pool, gc_lock_held


def _scaffold_precheck(repo: Path, body: str = "#!/bin/sh\nexit 0\n") -> None:
    """Commit scripts/precheck.sh on main (call BEFORE cutting release/feature branches
    so both the feature worktree and the _release worktree carry it)."""
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    pre = scripts_dir / "precheck.sh"
    pre.write_text(body)
    pre.chmod(0o755)
    subprocess.run(["git", "add", "scripts/precheck.sh"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "scaffold precheck"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)


def _make_repo_with_open_release_and_claim(tmp_repo_with_release: Path, fixed_owner: str,
                                           with_precheck: bool = True):
    # Gate 1 stub is committed on main FIRST so the feature worktree (cut from
    # main at claim) and the _release worktree (cut at new_release) both have it.
    if with_precheck:
        _scaffold_precheck(tmp_repo_with_release)
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Add fee cap")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    return feat, claim


def test_ship_merges_feat_into_release(tmp_repo_with_release: Path, fixed_owner: str):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    # Make a commit in the feature worktree.
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add feature.txt"], cwd=wt, check=True, capture_output=True)
    ship_current_work(wt)
    # Verify feature.txt is on release/1.1 (the _release worktree is checked out on it).
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    assert (rel_wt / "feature.txt").exists()


def test_ship_times_both_gate1_runs_under_the_feature_id(tmp_repo_with_release: Path, fixed_owner: str):
    from lib.gate_times import last_runs
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add feature.txt"], cwd=wt, check=True, capture_output=True)
    ship_current_work(wt)
    runs = last_runs(10)
    assert [(r["gate"], r["feature"], r["result"]) for r in runs] == [
        ("gate1", feat["id"], "pass"), ("gate1", f"{feat['id']} post-merge", "pass")]
    assert {r["repo"] for r in runs} == {tmp_repo_with_release.name}


def test_ship_refuses_dirty_tree(tmp_repo_with_release: Path, fixed_owner: str):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "uncommitted.txt").write_text("x")
    with pytest.raises(DirtyTreeError):
        ship_current_work(wt)


def test_ship_marks_catalog_shipped(tmp_repo_with_release: Path, fixed_owner: str):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "x.txt").write_text("y")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "x"], cwd=wt, check=True, capture_output=True)
    ship_current_work(wt)
    # Read the _RELEASE worktree catalog (NOT main) — that's where the populated catalog lives (D11).
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    cat = json.loads((rel_wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    f = next(e for e in cat if e["id"] == feat["id"])
    assert f["status"] == "shipped"
    assert f["release_version"] == "1.1"
    # MAIN's catalog must remain empty — no leakage to main (D11).
    main_cat = json.loads((tmp_repo_with_release / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    assert main_cat == []


def test_ship_failing_precheck_in_worktree_aborts_before_merge(tmp_repo_with_release: Path, fixed_owner: str):
    """Gate 1 failure in the FEATURE worktree must abort the ship before any
    merge touches the _release worktree."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    # Break precheck IN THE WORKTREE — Gate 1 verifies the code being shipped.
    (wt / "scripts" / "precheck.sh").write_text("#!/bin/sh\nexit 1\n")
    (wt / "x.txt").write_text("y")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "x"], cwd=wt, check=True, capture_output=True)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                 capture_output=True, text=True, check=True).stdout.strip()
    with pytest.raises(GateFailedError):
        ship_current_work(wt)
    # No merge happened: release HEAD unchanged, feature file absent.
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before
    assert not (rel_wt / "x.txt").exists()


def test_ship_runs_precheck_from_feature_worktree_then_release_worktree(tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path):
    """Gate 1 must execute the FEATURE WORKTREE's scripts/precheck.sh (cwd=worktree),
    and the post-merge re-verify must execute it from the _release worktree
    (cwd=rel_wt). The MAIN checkout's precheck.sh is made to exit 1, so the old
    behavior (resolving from the main checkout) would abort the ship."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    marker = tmp_path / "precheck-cwds.txt"

    # Worktree precheck records its cwd; committed on the feature branch.
    (wt / "scripts" / "precheck.sh").write_text(f"#!/bin/sh\npwd >> {marker}\nexit 0\n")
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: record precheck cwd"], cwd=wt, check=True, capture_output=True)

    # MAIN checkout's precheck now fails — if ship resolved precheck from the
    # main checkout (the A5 bug), the ship would raise GateFailedError.
    (tmp_repo_with_release / "scripts" / "precheck.sh").write_text("#!/bin/sh\nexit 1\n")
    subprocess.run(["git", "add", "."], cwd=tmp_repo_with_release, check=True)
    subprocess.run(["git", "commit", "-m", "break main precheck"], cwd=tmp_repo_with_release, check=True, capture_output=True)

    ship_current_work(wt)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    assert (rel_wt / "feature.txt").exists()
    cwds = [os.path.realpath(line) for line in marker.read_text().splitlines() if line.strip()]
    assert len(cwds) == 2, f"expected Gate 1 + post-merge re-verify runs, got {cwds}"
    assert cwds[0] == os.path.realpath(wt), "Gate 1 must run with cwd = feature worktree"
    assert cwds[1] == os.path.realpath(rel_wt), "post-merge re-verify must run with cwd = _release worktree"


def test_ship_warns_but_ships_when_precheck_absent(tmp_repo_with_release: Path, fixed_owner: str, capsys):
    """No scripts/precheck.sh in the relevant trees: ship must still work, but
    print a loud Gate 1 SKIPPED warning on stderr (not silently skip)."""
    feat, claim = _make_repo_with_open_release_and_claim(
        tmp_repo_with_release, fixed_owner, with_precheck=False)
    wt = Path(claim["worktree"])
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=wt, check=True, capture_output=True)

    result = ship_current_work(wt)

    assert result["ok"] is True
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    assert (rel_wt / "feature.txt").exists()
    err = capsys.readouterr().err
    assert "Gate 1 SKIPPED" in err
    assert "scripts/precheck.sh not found" in err
    assert str(wt) in err  # names the tree it looked in


def test_two_features_ship_into_same_release(tmp_repo_with_release: Path, fixed_owner: str):
    """Sequential ship of two features into one release — proves the file_lock
    doesn't break the normal path: both end up status=shipped and both feature
    files land on release/<v> in the _release worktree."""
    # Stub a passing Gate 1 script on main BEFORE cutting any branches.
    _scaffold_precheck(tmp_repo_with_release)
    new_release(tmp_repo_with_release, version="1.1")

    # Feature A.
    idea_a = new_idea(tmp_repo_with_release, title="Feature A")
    feat_a = promote_idea_to_refined(tmp_repo_with_release, idea_a["id"], allow_empty_spec=True)
    claim_a = claim_feature(tmp_repo_with_release, feat_a["id"], owner=fixed_owner)
    wt_a = Path(claim_a["worktree"])
    (wt_a / "feature_a.txt").write_text("A")
    subprocess.run(["git", "add", "."], cwd=wt_a, check=True)
    subprocess.run(["git", "commit", "-m", "feat: A"], cwd=wt_a, check=True, capture_output=True)
    ship_current_work(wt_a)

    # Feature B.
    idea_b = new_idea(tmp_repo_with_release, title="Feature B")
    feat_b = promote_idea_to_refined(tmp_repo_with_release, idea_b["id"], allow_empty_spec=True)
    claim_b = claim_feature(tmp_repo_with_release, feat_b["id"], owner=fixed_owner)
    wt_b = Path(claim_b["worktree"])
    (wt_b / "feature_b.txt").write_text("B")
    subprocess.run(["git", "add", "."], cwd=wt_b, check=True)
    subprocess.run(["git", "commit", "-m", "feat: B"], cwd=wt_b, check=True, capture_output=True)
    ship_current_work(wt_b)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    # Both feature files on release/1.1.
    assert (rel_wt / "feature_a.txt").exists()
    assert (rel_wt / "feature_b.txt").exists()
    # Both shipped in the _release catalog.
    cat = json.loads((rel_wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    by_id = {e["id"]: e for e in cat}
    assert by_id[feat_a["id"]]["status"] == "shipped"
    assert by_id[feat_b["id"]]["status"] == "shipped"


def test_ship_refuses_when_not_in_feature_worktree(tmp_repo_with_release: Path):
    new_release(tmp_repo_with_release, version="1.1")
    with pytest.raises(NotInFeatureWorktreeError):
        ship_current_work(tmp_repo_with_release)  # main checkout, not a feat worktree


# ── A6: a drifted/typo'd feature id must fail loudly, not silently no-op ───────


def _commit_feature_file(wt: Path) -> None:
    (wt / "feature.txt").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add feature.txt"], cwd=wt, check=True, capture_output=True)


def test_ship_unknown_catalog_entry_raises(tmp_repo_with_release: Path, fixed_owner: str):
    """If the worktree's marker feature id is missing from the release catalog
    (drift), ship must raise — not rewrite the catalog unchanged and 'succeed'."""
    from lib.catalog import CatalogEntryNotFoundError
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    cat = (tmp_repo_with_release / ".claude" / "worktrees" / "_release"
           / ".claude" / "refined_backlog" / "_catalog.json")
    cat.write_text("[]\n")  # simulate the entry drifting away
    with pytest.raises(CatalogEntryNotFoundError, match=feat["id"]):
        ship_current_work(wt)


def test_ship_main_reports_unknown_catalog_entry_cleanly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """CLI surface: exit 1 + one ERROR line naming the id — no traceback."""
    import sys as _sys
    from scripts.ship_current_work_to_release import main as ship_main
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    cat = (tmp_repo_with_release / ".claude" / "worktrees" / "_release"
           / ".claude" / "refined_backlog" / "_catalog.json")
    cat.write_text("[]\n")
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--no-deploy"])
    assert ship_main() == 1
    err = capsys.readouterr().err
    assert "ERROR: CatalogEntryNotFoundError" in err
    assert feat["id"] in err
    assert "Traceback" not in err


def test_ship_commits_crashed_catalog_mutation(tmp_repo_with_release: Path, fixed_owner: str):
    """M-2: a previous ship crashed between mark_shipped and the commit — the
    catalog already says shipped but the change is uncommitted. Re-running ship
    sees 'no change' from mark_shipped; it must still commit the dirty tree."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    # Crash simulation: mutate the _release catalog ON DISK, no commit.
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    cat_path = rel_wt / ".claude" / "refined_backlog" / "_catalog.json"
    cat = json.loads(cat_path.read_text())
    entry = next(e for e in cat if e["id"] == feat["id"])
    entry.update({"status": "shipped", "release_version": "1.1",
                  "shipped_at": "2026-01-01T00:00:00+00:00"})
    cat_path.write_text(json.dumps(cat, indent=2) + "\n")
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=rel_wt,
                           capture_output=True, text=True).stdout.strip()
    assert dirty, "precondition: the _release worktree must be dirty"

    result = ship_current_work(wt)
    assert result["ok"] is True

    porcelain = subprocess.run(["git", "status", "--porcelain"], cwd=rel_wt,
                               capture_output=True, text=True).stdout.strip()
    assert porcelain == "", "ship must commit the crashed catalog mutation"
    cat = json.loads(cat_path.read_text())
    assert next(e for e in cat if e["id"] == feat["id"])["status"] == "shipped"


def test_ship_main_reports_git_error_cleanly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """M-2: a GitError inside ship must exit 1 with one ERROR line — no raw
    traceback (GitError was missing from main()'s except tuple)."""
    import sys as _sys
    import scripts.ship_current_work_to_release as ship_mod
    from lib.git_ops import GitError

    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    def boom(*args, **kwargs):
        raise GitError("simulated: git commit failed")

    monkeypatch.setattr(ship_mod, "commit_paths", boom)
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--no-deploy"])
    assert ship_mod.main() == 1
    err = capsys.readouterr().err
    assert "ERROR: GitError" in err
    assert "Traceback" not in err


def test_ship_twice_is_idempotent_no_empty_recommit(tmp_repo_with_release: Path, fixed_owner: str):
    """Re-shipping an already-shipped feature stays OK: the catalog entry is
    already in the target state, so no rewrite/commit happens the second time."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    ship_current_work(wt)
    result = ship_current_work(wt)  # merge is 'Already up to date'; mark is a no-op
    assert result["ok"] is True
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    cat = json.loads((rel_wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    assert next(e for e in cat if e["id"] == feat["id"])["status"] == "shipped"


def test_help_does_not_ship(tmp_path):
    """--help must print usage and never reach ship_current_work()."""
    import subprocess, sys
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "scripts" / "ship_current_work_to_release.py"
    proc = subprocess.run([sys.executable, str(script), "--help"], cwd=tmp_path,
                          env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True)
    assert proc.returncode == 0
    out = proc.stdout.lower()
    assert "usage:" in out
    assert "--no-deploy" in proc.stdout, "the deploy flags must be documented in usage"


def test_deploy_and_no_deploy_are_mutually_exclusive(tmp_path):
    import subprocess, sys
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "scripts" / "ship_current_work_to_release.py"
    proc = subprocess.run([sys.executable, str(script), "--deploy", "--no-deploy"],
                          cwd=tmp_path, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True)
    assert proc.returncode == 2
    assert "not allowed with" in proc.stderr


def test_unrecognized_flag_exits_2_before_the_merge(tmp_path):
    """An unrecognised flag used to be silently ignored (sniffed via `in
    sys.argv`) and the ship still happened. Now argparse rejects it and exits
    2 before ship_current_work() — and therefore the merge — ever runs."""
    import subprocess, sys
    from pathlib import Path
    script = Path(__file__).resolve().parent.parent / "scripts" / "ship_current_work_to_release.py"
    proc = subprocess.run([sys.executable, str(script), "--frobnicate"],
                          cwd=tmp_path, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True)
    assert proc.returncode == 2
    assert "unrecognized argument" in proc.stderr


# ── Task 14: Gate 1 resolves precheck through the .release.json hooks block ────


def test_precheck_honours_a_custom_hooks_path(tmp_path):
    """Gate 1 resolves precheck from the hooks block, still from the FEATURE tree."""
    from scripts import ship_current_work_to_release as ship

    tree = tmp_path / "feature"
    (tree / "ci").mkdir(parents=True)
    (tree / ".release.json").write_text(json.dumps(
        {"version": "1.1", "in_progress": True, "hooks": {"precheck": "ci/check.sh"}}))
    sh = tree / "ci" / "check.sh"
    sh.write_text("#!/bin/sh\nexit 7\n")
    sh.chmod(0o755)

    assert ship._run_precheck(tree) == 7, "custom precheck path was not used"


def test_precheck_falls_back_to_scripts_precheck_sh(tmp_path):
    from scripts import ship_current_work_to_release as ship
    tree = tmp_path / "plain"
    (tree / "scripts").mkdir(parents=True)
    sh = tree / "scripts" / "precheck.sh"
    sh.write_text("#!/bin/sh\nexit 3\n")
    sh.chmod(0o755)
    assert ship._run_precheck(tree) == 3


def test_precheck_missing_still_returns_none(tmp_path):
    from scripts import ship_current_work_to_release as ship
    tree = tmp_path / "empty"
    tree.mkdir()
    assert ship._run_precheck(tree) is None


def test_precheck_refuses_a_hooks_path_outside_the_tree(tmp_path):
    """Unit: an unusable hooks.precheck makes Gate 1 RAISE, never silently skip."""
    from scripts import ship_current_work_to_release as ship

    tree = tmp_path / "rel"
    tree.mkdir()
    (tree / ".release.json").write_text(json.dumps(
        {"version": "1.1", "in_progress": True, "hooks": {"precheck": "../../evil.sh"}}))

    with pytest.raises(GateFailedError):
        ship._run_precheck(tree)


def test_bad_hooks_path_post_merge_rolls_back_the_merge(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """End-to-end: a Gate 1 refusal AFTER the merge must reset release/<v>.

    Reachable for real: the RELEASE branch's .release.json carries a bad
    hooks.precheck while the feature branch's (cut from main) does not — so the
    pre-merge Gate 1 passes, `git merge --no-ff` commits, and only then does
    Gate 1 refuse. Without the rollback at the post-merge call site the feature
    stays merged on release/<v> while ship reports failure.
    """
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    rj = rel_wt / ".release.json"
    state = json.loads(rj.read_text())
    state["hooks"] = {"precheck": "/etc/passwd"}  # absolute → refused
    rj.write_text(json.dumps(state, indent=2) + "\n")
    subprocess.run(["git", "commit", "-am", "poison hooks.precheck on the release branch"],
                   cwd=rel_wt, check=True, capture_output=True)

    # Precondition: the FEATURE tree has no hooks block, so pre-merge Gate 1
    # passes and the failure can only happen post-merge.
    assert json.loads((wt / ".release.json").read_text()).get("hooks") is None
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                 capture_output=True, text=True, check=True).stdout.strip()

    with pytest.raises(GateFailedError):
        ship_current_work(wt)

    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before, "the merge was left standing on release/<v>"
    assert not (rel_wt / "feature.txt").exists(), "the feature file is still on release/<v>"
    porcelain = subprocess.run(["git", "status", "--porcelain"], cwd=rel_wt,
                               capture_output=True, text=True).stdout.strip()
    assert porcelain == "", f"the _release worktree was left dirty: {porcelain}"


# ── Final review #3: ship's post-merge deploy also resolves through hooks ──────


def test_ship_main_runs_a_custom_hooks_deploy_local(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """ship hardcoded rel_wt/scripts/deploy-local.sh while promote resolved the
    same key through resolve_hook, so a repo with a custom hooks.deploy_local got
    a deploy from promote and a SILENT no-op from ship (the .exists() gate just
    failed) — despite ship/SKILL.md advertising "the repo's own local deploy
    script (default scripts/deploy-local.sh)"."""
    import sys as _sys
    import scripts.ship_current_work_to_release as ship_mod

    repo = tmp_repo_with_release
    _scaffold_precheck(repo)
    # Custom deploy script + hooks block committed on main BEFORE the branches are
    # cut, so both the feature worktree and the _release worktree carry them.
    (repo / "ci").mkdir()
    dep = repo / "ci" / "deploy.sh"
    dep.write_text("#!/bin/sh\ntouch custom-deploy.ran\nexit 0\n")
    dep.chmod(0o755)
    rj = repo / ".release.json"
    state = json.loads(rj.read_text())
    state["hooks"] = {"deploy_local": "ci/deploy.sh"}
    rj.write_text(json.dumps(state, indent=2) + "\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "custom deploy hook"], cwd=repo,
                   check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)

    feat, claim = _make_repo_with_open_release_and_claim(repo, fixed_owner,
                                                        with_precheck=False)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--deploy"])
    assert ship_mod.main() == 0

    rel_wt = repo / ".claude" / "worktrees" / "_release"
    assert (rel_wt / "custom-deploy.ran").exists(), (
        "ship skipped the custom hooks.deploy_local script"
    )
    out = capsys.readouterr().out
    assert "Running local deployment" in out


def test_ship_main_refuses_a_bad_hooks_deploy_local_loudly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """An unusable hooks.deploy_local must not silently skip the deploy. It is
    raised AFTER the merge landed, so the message must say the ship succeeded and
    hand over the manual command — and the exit code stays 0, matching the
    existing precedent that a deploy script which runs and fails also leaves ship
    successful."""
    import sys as _sys
    import scripts.ship_current_work_to_release as ship_mod

    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    rj = rel_wt / ".release.json"
    state = json.loads(rj.read_text())
    state["hooks"] = {"deploy_local": "/usr/bin/true"}  # absolute → refused
    rj.write_text(json.dumps(state, indent=2) + "\n")
    subprocess.run(["git", "commit", "-am", "poison hooks.deploy_local"],
                   cwd=rel_wt, check=True, capture_output=True)
    # Precondition: the FEATURE tree has no hooks block, so Gate 1 is unaffected.
    assert json.loads((wt / ".release.json").read_text()).get("hooks") is None

    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--deploy"])
    assert ship_mod.main() == 0, "the merge landed; ship must not report failure"

    captured = capsys.readouterr()
    assert "REFUSED" in captured.err
    assert "deploy_local" in captured.err
    assert "SUCCEEDED" in captured.err, "the message must say the merge landed"
    assert "deploy by hand" in captured.err, "the manual command must be offered"
    assert "Traceback" not in captured.err
    # The merge really did stand — this is not the rollback path.
    assert (rel_wt / "feature.txt").exists()


def _scaffold_epic_check(repo: Path, body: str = "#!/bin/sh\nexit 0\n") -> None:
    """Commit scripts/epic-check.sh on main BEFORE cutting release/feature
    branches, same pattern as _scaffold_precheck, so the release tree snapshot
    G-E2 runs against carries it."""
    d = repo / "scripts"
    d.mkdir(exist_ok=True)
    f = d / "epic-check.sh"
    f.write_text(body)
    f.chmod(0o755)
    subprocess.run(["git", "add", "scripts/epic-check.sh"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "scaffold epic-check"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)


def _ship_single_slice_epic_feature(repo: Path, fixed_owner: str, epic_check_body: str):
    """Scaffold precheck + epic-check on main, open a 1-slice epic, promote that
    slice into a feature, claim + ship it. Completeness is true the moment this
    single slice ships, so this ship is the one that wins the G-E2 CAS.
    Returns (epic_id, feature_id, rel_wt)."""
    _scaffold_precheck(repo)
    _scaffold_epic_check(repo, epic_check_body)
    new_release(repo, version="1.1")
    epic = epic_open(repo, "Cap the risk")
    epic_id = epic["epic"]["id"]
    fan = epic_fanout(repo, epic_id, ["cap it"])
    idea_id = fan["ideas"][0]["id"]
    feat = promote_idea_to_refined(repo, idea_id, allow_empty_spec=True)
    claim = claim_feature(repo, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    ship_current_work(wt)
    rel_wt = repo / ".claude" / "worktrees" / "_release"
    return epic_id, feat["id"], rel_wt, wt


def test_failing_epic_check_leaves_the_merge_standing(tmp_repo_with_release: Path, fixed_owner: str):
    """v1 rolled the merge back on ANY post-merge gate failure; that erased the
    failure record ship_current_work_to_release.py:earlier wrote and made a
    re-run land on an emptied tree. The epic outcome check is NOT that gate —
    G-E3 (Task 4) guards the way to main, so a failing epic must leave
    release/<v> exactly as shipped."""
    repo = tmp_repo_with_release
    epic_id, feature_id, rel_wt, _wt = _ship_single_slice_epic_feature(
        repo, fixed_owner, "#!/bin/sh\nexit 3\n"
    )
    epic_cat = json.loads((rel_wt / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    epic_entry = next(e for e in epic_cat if e["id"] == epic_id)
    assert epic_entry["status"] == "failed_verification"

    refined_cat = json.loads((rel_wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    feature_entry = next(e for e in refined_cat if e["id"] == feature_id)
    assert feature_entry["status"] == "shipped"  # merge still standing

    log = subprocess.run(["git", "log", "--oneline", "-5"], cwd=rel_wt,
                         capture_output=True, text=True, check=True).stdout
    assert feature_id in log


def test_second_ship_does_not_run_a_second_check(tmp_repo_with_release: Path, fixed_owner: str):
    """The CAS must let exactly one caller through. try_begin_verification's own
    lost-CAS behavior is unit-tested in tests/test_epic.py — this proves the
    SHIP WIRING actually honors it: a re-ship of an already-verified epic's
    feature (worktree clean, merge a no-op, HEAD unchanged) must not re-run
    epic-check.sh, because try_begin_verification refuses a non-idle status
    without --force."""
    repo = tmp_repo_with_release
    epic_id, feature_id, rel_wt, wt = _ship_single_slice_epic_feature(
        repo, fixed_owner, '#!/bin/sh\necho ran >> "$PSRW_EPIC_DIR/marker"\nexit 0\n'
    )
    epic_dir = rel_wt / ".claude" / "epic_backlog"
    marker = next(epic_dir.glob(f"{epic_id}-*")) / "marker"
    assert marker.read_text().count("\n") == 1

    epic_cat = json.loads((rel_wt / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    assert next(e for e in epic_cat if e["id"] == epic_id)["status"] == "verified"

    # Re-ship the same, already-merged feature worktree — a no-op merge, so HEAD
    # does not move and the feature stays "shipped" (mark_shipped is idempotent).
    ship_current_work(wt)

    assert marker.read_text().count("\n") == 1, "epic-check.sh must not have run again"
    epic_cat = json.loads((rel_wt / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    assert next(e for e in epic_cat if e["id"] == epic_id)["status"] == "verified"


# ── Silent deploy skip: a missing deploy script must be announced ──────────────


def _ship_main(repo: Path, fixed_owner: str, monkeypatch, *flags: str) -> int:
    import sys as _sys
    import scripts.ship_current_work_to_release as ship_mod
    feat, claim = _make_repo_with_open_release_and_claim(repo, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", *flags])
    return ship_mod.main()


def test_ship_main_announces_when_no_local_deploy_is_configured(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """No scripts/deploy-local.sh and no hooks.deploy_local: ship used to print
    NOTHING about the deploy, so a stale local cluster went unnoticed."""
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch) == 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "no local deploy configured" in text
    assert "scripts/deploy-local.sh" in text and "hooks.deploy_local" in text


def test_ship_main_no_deploy_flag_is_not_reported_as_unconfigured(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """--no-deploy is an explicit choice: it must not print the 'not configured'
    notice (the two reasons for skipping stay distinguishable)."""
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy") == 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "no local deploy configured" not in text
    assert "--no-deploy" in text


# ── Rollback precision and the --no-sync-main emergency bypass (release/1.6) ───


def test_ship_post_merge_gate1_failure_rolls_back_to_exact_pre_sha(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """A Gate 1 failure after the merge resets release/<v> to the exact head
    recorded at the start of the lock (not HEAD~1)."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    precheck = rel_wt / "scripts" / "precheck.sh"
    precheck.parent.mkdir(parents=True, exist_ok=True)
    precheck.write_text("#!/bin/sh\nexit 1\n")
    precheck.chmod(0o755)
    subprocess.run(["git", "add", "scripts/precheck.sh"], cwd=rel_wt, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "failing precheck on release"], cwd=rel_wt, check=True)

    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                 capture_output=True, text=True, check=True).stdout.strip()

    with pytest.raises(GateFailedError):
        ship_current_work(wt)

    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before


def test_ship_no_sync_main_skips_absorbing_main(tmp_repo_with_release: Path, fixed_owner: str):
    """--no-sync-main: the feature lands on release/<v> AS IS; a hotfix on
    origin/main is NOT merged in, and the result says the sync was skipped
    (None), not that the release was up to date (0)."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    repo = tmp_repo_with_release
    rel_wt = repo / ".claude" / "worktrees" / "_release"
    (repo / "hotfix.txt").write_text("emergency fix\n")
    subprocess.run(["git", "add", "hotfix.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "hotfix on main"], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True)

    res = ship_current_work(wt, no_sync_main=True)
    assert res["ok"]
    assert res["main_synced"] is None
    assert not (rel_wt / "hotfix.txt").exists(), "--no-sync-main must not absorb main"
    assert (rel_wt / "feature.txt").exists()


def test_ship_main_no_sync_main_flag_is_wired_and_announced(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """The CLI flag reaches ship_current_work, and the skipped sync is said out
    loud — an operator must not mistake a bypassed ship for a synced one.
    (Whether main is actually left unabsorbed is proven at the function level
    above; _ship_main opens the release itself, so a hotfix cannot be landed
    in between here.)"""
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch,
                      "--no-sync-main", "--no-deploy", "--keep-worktree") == 0
    text = "".join(capsys.readouterr())
    assert "Main sync SKIPPED (--no-sync-main)" in text and "psrw sync-main" in text
    assert '"main_synced": null' in text


def test_ship_teardown_removes_worktree_and_drops_claim(
    tmp_repo_with_release: Path, fixed_owner: str
):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)

    claims_file = tmp_repo_with_release / ".claude" / "state" / "claims.json"
    assert feat["id"] in json.loads(claims_file.read_text())

    res = ship_current_work(wt, teardown=True)
    assert res["ok"]
    assert res["teardown"]["ok"] is True
    assert not wt.exists()
    assert feat["id"] not in json.loads(claims_file.read_text())


def test_ship_main_teardown_and_keep_worktree_flag(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    # With --keep-worktree, worktree must stay intact
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    monkeypatch.chdir(wt)

    import sys as _sys
    import scripts.ship_current_work_to_release as ship_mod
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--no-deploy", "--keep-worktree"])
    assert ship_mod.main() == 0
    assert wt.is_dir()
    out = capsys.readouterr().out
    assert "kept (--keep-worktree)" in out



def _two_features_editing_shared_file(repo: Path, fixed_owner: str, sentinel: Path,
                                      attributes: str | None = None):
    """Ship feature A (shared.txt = "A"), then return feature B's worktree with a
    conflicting shared.txt = "B" commit. Gate 1 appends to `sentinel`, so a test
    can prove whether it ran; it is reset after A's ship."""
    _scaffold_precheck(repo, f'#!/bin/sh\necho ran >> "{sentinel}"\n')
    (repo / "shared.txt").write_text("base\n")
    paths = ["shared.txt"]
    if attributes:
        (repo / ".gitattributes").write_text(attributes)
        paths.append(".gitattributes")
    subprocess.run(["git", "add", *paths], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "shared base"], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True)
    new_release(repo, version="1.1")
    wts = []
    for title, body in (("Feature A", "A\n"), ("Feature B", "B\n")):
        idea = new_idea(repo, title=title)
        feat = promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)
        wt = Path(claim_feature(repo, feat["id"], owner=fixed_owner)["worktree"])
        (wt / "shared.txt").write_text(body)
        subprocess.run(["git", "commit", "-q", "-am", f"feat: {title}"], cwd=wt, check=True)
        wts.append((wt, feat))
    ship_current_work(wts[0][0])
    sentinel.unlink()
    return wts[1]


def test_ship_refuses_a_conflicting_feature_before_gate1(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path
):
    """P1: a feature that cannot merge into release/<v> is refused by the
    merge-tree precheck before Gate 1 runs, with the release untouched."""
    import time
    sentinel = tmp_path / "gate1-ran"
    wt, feat = _two_features_editing_shared_file(tmp_repo_with_release, fixed_owner, sentinel)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                 capture_output=True, text=True, check=True).stdout.strip()
    t0 = time.monotonic()
    with pytest.raises(GateFailedError) as ei:
        ship_current_work(wt)
    elapsed = time.monotonic() - t0
    msg = str(ei.value)
    assert f"feat/{feat['id']}" in msg and "shared.txt" in msg
    assert "(nothing run, nothing merged)" in msg
    assert not sentinel.exists(), "Gate 1 must not run on a doomed merge"
    assert elapsed < 5, f"precheck refusal took {elapsed:.2f}s"
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=rel_wt,
                                capture_output=True, text=True, check=True).stdout.strip()
    assert head_after == head_before
    assert (rel_wt / "shared.txt").read_text() == "A\n"


def test_ship_conflict_precheck_falls_through_on_a_merge_attribute(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, capsys
):
    """merge-tree may not honour custom .gitattributes merge drivers: a conflict
    on a path with a merge= attribute must warn and fall through to today's
    flow (Gate 1 runs, the real merge decides), never refuse early."""
    sentinel = tmp_path / "gate1-ran"
    wt, feat = _two_features_editing_shared_file(
        tmp_repo_with_release, fixed_owner, sentinel, attributes="shared.txt merge=custom\n")
    with pytest.raises(GateFailedError) as ei:
        ship_current_work(wt)
    assert "merge of feat/" in str(ei.value), "the real merge, not the precheck, must refuse"
    assert "conflict precheck skipped" in capsys.readouterr().err
    assert sentinel.exists(), "fall-through must run today's Gate 1"


def test_ship_refuses_a_missing_feature_branch_before_gate1(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path
):
    """A feat/<id> branch that no longer exists is refused with a clear message
    before Gate 1, not as an opaque merge-tree failure."""
    sentinel = tmp_path / "gate1-ran"
    _scaffold_precheck(tmp_repo_with_release, f'#!/bin/sh\necho ran >> "{sentinel}"\n')
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Gone")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    wt = Path(claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)["worktree"])
    subprocess.run(["git", "checkout", "-q", "--detach"], cwd=wt, check=True)
    subprocess.run(["git", "branch", "-q", "-D", f"feat/{feat['id']}"], cwd=wt, check=True)
    with pytest.raises(GateFailedError) as ei:
        ship_current_work(wt)
    assert f"feat/{feat['id']} does not exist" in str(ei.value)
    assert not sentinel.exists()


@pytest.mark.parametrize("mode", ["refuse", "artifacts", "skip", "config"])
def test_design_gate_ship(tmp_repo_with_release: Path, fixed_owner: str, mode: str, capsys):
    from scripts.ship_current_work_to_release import FeatureNotReadyError
    from lib.slug import slugify

    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "screen.tsx").write_text("export default 1\n")
    if mode == "artifacts":
        folder = wt / ".claude" / "refined_backlog" / f"{feat['id']}-{slugify(feat['title'])}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "design-brief.md").write_text("brief")
        (folder / "critique.md").write_text("critique")
    if mode == "config":
        config = tmp_repo_with_release / ".claude" / "worktrees" / "_release" / ".release.json"
        state = json.loads(config.read_text())
        state["design_gate"] = False
        config.write_text(json.dumps(state, indent=2) + "\n")
        subprocess.run(["git", "add", ".release.json"], cwd=config.parent, check=True)
        subprocess.run(["git", "commit", "-m", "disable design gate"], cwd=config.parent, check=True, capture_output=True)
    subprocess.run(["git", "add", "-f", "screen.tsx"], cwd=wt, check=True)
    if mode == "artifacts":
        subprocess.run(["git", "add", "-f", str(folder.relative_to(wt))], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "UI change"], cwd=wt, check=True, capture_output=True)
    if mode == "refuse":
        with pytest.raises(FeatureNotReadyError, match="screen.tsx") as error:
            ship_current_work(wt)
        assert "design-brief.md" in str(error.value) and "critique.md" in str(error.value)
    else:
        ship_current_work(wt, skip_design_gate=(mode == "skip"))
        assert (tmp_repo_with_release / ".claude" / "worktrees" / "_release" / "screen.tsx").exists()
        if mode == "skip":
            assert "Design gate SKIPPED (--skip-design-gate)" in capsys.readouterr().err


def test_ship_passes_pre_sha_as_psrw_gate_base_on_release_reverify(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, monkeypatch
):
    monkeypatch.delenv("PSRW_GATE_BASE", raising=False)
    bases_log = tmp_path / "gate-bases.txt"
    _scaffold_precheck(
        tmp_repo_with_release,
        f'#!/bin/sh\necho "$(basename "$PWD"):${{PSRW_GATE_BASE:-unset}}" >> "{bases_log}"\nexit 0\n',
    )
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Check gate base")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "docs.md").write_text("hi\n")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "docs: add hi"], cwd=wt, check=True, capture_output=True)

    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    pre_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=rel_wt, capture_output=True, text=True, check=True
    ).stdout.strip()

    ship_current_work(wt)
    lines = bases_log.read_text().strip().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith(":unset")
    assert lines[1] == f"_release:{pre_sha}"


def test_ship_skips_second_gate1_when_merged_tree_matches_feature_tree(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.delenv("PSRW_ALWAYS_DOUBLE_GATE", raising=False)
    runs_log = tmp_path / "gate-runs.txt"
    _scaffold_precheck(
        tmp_repo_with_release,
        f'#!/bin/sh\necho "$(basename "$PWD")" >> "{runs_log}"\nexit 0\n',
    )
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title="Fast-forward feature")
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])

    # Sync feature branch with release/1.1 so merging feat -> release produces
    # the exact same tree SHA as the feature worktree.
    subprocess.run(["git", "merge", "--no-edit", "release/1.1"], cwd=wt, check=True, capture_output=True)
    (wt / "ff_feature.txt").write_text("fast-forward\n")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add ff_feature"], cwd=wt, check=True, capture_output=True)

    ship_current_work(wt)
    runs = runs_log.read_text().strip().splitlines()
    assert len(runs) == 1
    assert runs[0] == wt.name
    assert "Gate 1 post-merge skipped" in capsys.readouterr().out
    assert (tmp_repo_with_release / ".claude" / "worktrees" / "_release" / "ff_feature.txt").exists()


def test_ship_runs_second_gate1_on_divergent_merge_and_when_forced(
    tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, monkeypatch
):
    runs_log = tmp_path / "gate-runs.txt"
    _scaffold_precheck(
        tmp_repo_with_release,
        f'#!/bin/sh\necho "$(basename "$PWD")" >> "{runs_log}"\nexit 0\n',
    )
    new_release(tmp_repo_with_release, version="1.1")
    idea1 = new_idea(tmp_repo_with_release, title="Divergent feature")
    feat1 = promote_idea_to_refined(tmp_repo_with_release, idea1["id"], allow_empty_spec=True)
    claim1 = claim_feature(tmp_repo_with_release, feat1["id"], owner=fixed_owner)
    wt1 = Path(claim1["worktree"])
    (wt1 / "div.txt").write_text("div\n")
    subprocess.run(["git", "add", "."], cwd=wt1, check=True)
    subprocess.run(["git", "commit", "-m", "feat: divergent"], cwd=wt1, check=True, capture_output=True)

    # Without syncing release/1.1 into wt1, release/1.1 has catalog/release commits
    # that wt1 lacks, so merged tree != feature tree -> Gate 1 MUST run twice.
    monkeypatch.delenv("PSRW_ALWAYS_DOUBLE_GATE", raising=False)
    ship_current_work(wt1)
    assert len(runs_log.read_text().strip().splitlines()) == 2

    # Even on an identical-tree FF merge, PSRW_ALWAYS_DOUBLE_GATE=1 forces Gate 1 twice.
    runs_log.write_text("")
    idea2 = new_idea(tmp_repo_with_release, title="Forced double gate feature")
    feat2 = promote_idea_to_refined(tmp_repo_with_release, idea2["id"], allow_empty_spec=True)
    claim2 = claim_feature(tmp_repo_with_release, feat2["id"], owner=fixed_owner)
    wt2 = Path(claim2["worktree"])
    subprocess.run(["git", "merge", "--no-edit", "release/1.1"], cwd=wt2, check=True, capture_output=True)
    (wt2 / "forced.txt").write_text("forced\n")
    subprocess.run(["git", "add", "."], cwd=wt2, check=True)
    subprocess.run(["git", "commit", "-m", "feat: forced"], cwd=wt2, check=True, capture_output=True)

    monkeypatch.setenv("PSRW_ALWAYS_DOUBLE_GATE", "1")
    ship_current_work(wt2)
    assert len(runs_log.read_text().strip().splitlines()) == 2


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_teardown_refuses_while_another_process_is_inside(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    assert ship_current_work(wt)["ok"]

    lock_seen = []
    real_check = worktree_gc.has_running_process_in
    monkeypatch.setattr(worktree_gc, "has_running_process_in",
                        lambda p, **kw: lock_seen.append(gc_lock_held(tmp_repo_with_release, p)) or real_check(p, **kw))

    proc = subprocess.Popen(["sleep", "30"], cwd=wt)
    try:
        ok, reason = teardown_worktree(tmp_repo_with_release, wt, feat["id"])
    finally:
        proc.kill()
        proc.wait()
    assert (ok, reason) == (False, L1_REASON)
    assert wt.is_dir()
    assert lock_seen == [True]

    ok, reason = teardown_worktree(tmp_repo_with_release, wt, feat["id"])
    assert (ok, reason) == (True, "removed")
    assert not wt.exists()


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_teardown_proceeds_when_only_self_is_inside(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    assert ship_current_work(wt)["ok"]
    monkeypatch.chdir(wt)

    ok, reason = teardown_worktree(tmp_repo_with_release, wt, feat["id"])
    assert (ok, reason) == (True, "removed")
    assert not wt.exists()


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_psrw_ship_from_a_shell_inside_the_worktree_tears_it_down(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """Real processes: `cd wt && psrw ship` = shell (cwd wt) -> psrw -> ship script.
    The shell is the caller's own ancestor, so ship must not refuse on it."""
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    psrw = Path(ship_mod.__file__).resolve().parent.parent / "bin" / "psrw"
    cp = subprocess.run(["sh", "-c", f'"{psrw}" ship --no-deploy; exit $?'],
                        cwd=wt, capture_output=True, text=True)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert f"Worktree {wt.name} removed." in cp.stdout, cp.stdout + cp.stderr
    assert not wt.exists()


# ── L1: ship names the processes that keep a worktree alive ─────────────────────


def _ship_main_with_sleeper(repo: Path, fixed_owner: str, monkeypatch, *flags: str) -> tuple[int, int, Path]:
    import sys as _sys
    feat, claim = _make_repo_with_open_release_and_claim(repo, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", "--no-deploy", *flags])
    proc = subprocess.Popen(["sleep", "30"], cwd=wt)
    try:
        return ship_mod.main(), proc.pid, wt
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
@pytest.mark.parametrize("flags, refusal", [
    ((), None),
    ((), "S5: non-allowlisted ignored file present: .env"),
    (("--keep-worktree",), None),
])
def test_ship_main_warns_with_surviving_pids_whenever_worktree_is_kept(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys, flags, refusal
):
    """AC-5: L1 refusal, an S4/S5 refusal masking a live process, and --keep-worktree all name it."""
    if refusal:
        monkeypatch.setattr(ship_mod, "teardown_worktree", lambda *a: (False, refusal))
    rc, pid, wt = _ship_main_with_sleeper(tmp_repo_with_release, fixed_owner, monkeypatch, *flags)
    assert rc == 0
    assert wt.is_dir()
    captured = capsys.readouterr()
    assert f"sleep (pid={pid})" in captured.err
    assert "⚠️  L1: processes still running" in captured.err
    if not flags and not refusal:
        assert f"kept: {L1_REASON}" in captured.out


def test_ship_main_keep_worktree_without_other_processes_prints_no_l1_warning(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    monkeypatch.setattr(ship_mod, "list_running_processes_in", lambda wt, **kw: [])
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy", "--keep-worktree") == 0
    assert "L1" not in capsys.readouterr().err


def test_ship_main_l1_warning_crash_never_fails_a_merged_ship(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    def boom(wt, **kw):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
    monkeypatch.setattr(ship_mod, "list_running_processes_in", boom)
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy", "--keep-worktree") == 0
    assert "Could not list processes" in capsys.readouterr().err


def test_ship_main_warns_when_lsof_cannot_list_processes(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    monkeypatch.setattr(ship_mod, "list_running_processes_in", lambda wt, **kw: None)
    assert _ship_main(tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy", "--keep-worktree") == 0
    assert "Could not list processes" in capsys.readouterr().err


# ── Sibling sweep is opt-in; every removal is audit-logged ──────────────────────


def _gc_log(repo: Path) -> list[dict]:
    log = repo / ".claude" / "state" / "worktree-gc.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()]


def _ship_with_idle_sibling(repo: Path, fixed_owner: str, monkeypatch, *flags: str) -> tuple[Path, Path]:
    """Ship A (worktree kept), then run `psrw ship` for B. A is made sweep-eligible by
    dropping the idle window, so only the opt-in logic decides whether it survives."""
    import sys as _sys
    _, claim_a = _make_repo_with_open_release_and_claim(repo, fixed_owner)
    wt_a = Path(claim_a["worktree"])
    _commit_feature_file(wt_a)
    ship_current_work(wt_a)

    idea = new_idea(repo, title="Feature B")
    feat_b = promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)
    wt_b = Path(claim_feature(repo, feat_b["id"], owner=fixed_owner)["worktree"])
    (wt_b / "b.txt").write_text("B")
    subprocess.run(["git", "add", "b.txt"], cwd=wt_b, check=True)
    subprocess.run(["git", "commit", "-m", "feat: B"], cwd=wt_b, check=True, capture_output=True)

    real = ship_mod.removable
    monkeypatch.setattr(ship_mod, "removable",
                        lambda r, w, **kw: real(r, w, **{**kw, "idle_window_hours": 0}))
    monkeypatch.chdir(wt_b)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py", *flags])
    assert ship_mod.main() == 0
    return wt_a, wt_b


@pytest.fixture
def no_sweep_env(monkeypatch):
    monkeypatch.delenv("PSRW_NO_SIBLING_SWEEP", raising=False)


@pytest.mark.parametrize("flags", [(), ("--no-deploy",), ("--sweep-siblings", "--no-sweep-siblings")])
def test_ship_keeps_idle_sibling_unless_sweep_is_on(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, no_sweep_env, flags
):
    wt_a, wt_b = _ship_with_idle_sibling(tmp_repo_with_release, fixed_owner, monkeypatch, *flags)
    assert wt_a.is_dir()
    assert not wt_b.exists()


def test_ship_sweep_siblings_flag_sweeps_and_logs_both_sources(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, no_sweep_env
):
    wt_a, wt_b = _ship_with_idle_sibling(
        tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy", "--sweep-siblings")
    assert not wt_a.exists()
    assert not wt_b.exists()
    assert [(e["source"], e["worktree"]) for e in _gc_log(tmp_repo_with_release)] == [
        ("ship_self", wt_b.name), ("ship_sibling_sweep", wt_a.name)]


def test_env_var_blocks_sibling_sweep_even_with_flag(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    monkeypatch.setenv("PSRW_NO_SIBLING_SWEEP", "1")
    wt_a, wt_b = _ship_with_idle_sibling(
        tmp_repo_with_release, fixed_owner, monkeypatch, "--no-deploy", "--sweep-siblings")
    assert wt_a.is_dir()
    assert not wt_b.exists()


def test_teardown_appends_audit_record(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    ship_current_work(wt)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, check=True,
                          capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(ship_mod, "list_ignored_entries", lambda w: [f"f{i}" for i in range(60)])

    assert teardown_worktree(tmp_repo_with_release, wt, feat["id"]) == (True, "removed")

    [entry] = _gc_log(tmp_repo_with_release)
    assert datetime.fromisoformat(entry.pop("ts")).utcoffset() == timedelta(0)
    assert entry == {"source": "ship_self", "feature": feat["id"], "worktree": wt.name,
                     "branch": f"feat/{feat['id']}", "head_sha": head,
                     "ignored_entries": [f"f{i}" for i in range(50)]}


def test_teardown_survives_an_unwritable_audit_log(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
):
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    ship_current_work(wt)
    (tmp_repo_with_release / ".claude" / "state" / "worktree-gc.jsonl").mkdir(parents=True)

    assert teardown_worktree(tmp_repo_with_release, wt, feat["id"]) == (True, "removed")
    assert not wt.exists()
    assert "audit log" in capsys.readouterr().err


# ── Gate pools: slot timeout, light pool, re-entrancy marker ──────────────────


def _head(tree: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree, capture_output=True, text=True, check=True).stdout.strip()


def test_ship_main_reports_a_gate_slot_timeout_without_a_traceback(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    import sys as _sys
    from lib.gate_times import last_runs
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    before = _head(rel_wt)
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py"])
    with full_heavy_pool(monkeypatch):
        assert ship_mod.main() == 1
    err = capsys.readouterr().err
    assert err.count("ERROR: TimeoutError: no heavy gate slot free") == 1
    assert "Traceback" not in err
    assert "held by: slot0: 99999 gate2 some-other-repo" in err
    assert f"gate1 {tmp_repo_with_release.name} {feat['id']}" in err
    assert _head(rel_wt) == before
    rows = last_runs(10)
    assert [(r["gate"], r["feature"], r["result"], r["weight"], r["duration_s"]) for r in rows] == [
        ("gate1", feat["id"], "slot_timeout", "heavy", 0.0)]
    assert 0.2 <= rows[0]["wait_s"] < 5


def test_slot_timeout_after_the_merge_puts_the_release_back(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    import contextlib
    import sys as _sys
    from lib.gate_times import last_runs
    monkeypatch.setenv("PSRW_ALWAYS_DOUBLE_GATE", "1")
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    before = _head(rel_wt)
    real, labels = ship_mod.gate_slot, []

    @contextlib.contextmanager
    def pool_fills_up_after_the_first_gate(label, **kw):
        labels.append(label)
        with contextlib.ExitStack() as stack:
            if len(labels) == 2:
                assert _head(rel_wt) != before, "the second wait starts after the merge"
                stack.enter_context(full_heavy_pool(monkeypatch))
            yield stack.enter_context(real(label, **kw))

    monkeypatch.setattr(ship_mod, "gate_slot", pool_fills_up_after_the_first_gate)
    monkeypatch.chdir(wt)
    monkeypatch.setattr(_sys, "argv", ["ship_current_work_to_release.py"])
    assert ship_mod.main() == 1
    err = capsys.readouterr().err
    assert len(labels) == 2
    assert err.count("ERROR: TimeoutError: no heavy gate slot free") == 1
    assert "Traceback" not in err
    assert _head(rel_wt) == before
    assert [(r["gate"], r["result"], r["weight"]) for r in last_runs(10)] == [
        ("gate1", "pass", "heavy"), ("gate1", "slot_timeout", "heavy")]


def test_light_repo_ships_while_the_heavy_pool_is_full(
        tmp_repo_with_release: Path, fixed_owner: str, tmp_path: Path, monkeypatch):
    import re
    from lib.gate_times import last_runs
    monkeypatch.setenv("PSRW_ALWAYS_DOUBLE_GATE", "1")
    rj = tmp_repo_with_release / ".release.json"
    rj.write_text(json.dumps({**json.loads(rj.read_text()), "gate_weight": "light"}, indent=2) + "\n")
    subprocess.run(["git", "commit", "-am", "chore: gate_weight light"], cwd=tmp_repo_with_release,
                   check=True, capture_output=True)
    held_log = tmp_path / "held.txt"
    _scaffold_precheck(tmp_repo_with_release,
                       f'#!/bin/sh\necho "${{PSRW_GATE_HELD:-unset}}" >> "{held_log}"\nexit 0\n')
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner, with_precheck=False)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    with full_heavy_pool(monkeypatch):
        ship_current_work(wt)
    runs = last_runs(10)
    assert [(r["gate"], r["result"], r["weight"]) for r in runs] == [("gate1", "pass", "light")] * 2
    assert all(r["wait_s"] < 5 for r in runs)
    held = held_log.read_text().split()
    assert len(held) == 2 and all(re.fullmatch(r"light\d\.lock:\d+", h) for h in held), held
    assert os.environ.get("PSRW_GATE_HELD") is None


def test_heavy_is_the_default_and_rows_carry_weight_and_wait(tmp_repo_with_release: Path, fixed_owner: str):
    from lib import gate_lock
    from lib.gate_times import last_runs
    feat, claim = _make_repo_with_open_release_and_claim(tmp_repo_with_release, fixed_owner)
    wt = Path(claim["worktree"])
    _commit_feature_file(wt)
    ship_current_work(wt)
    runs = last_runs(10)
    assert runs and all(r["weight"] == "heavy" and isinstance(r["wait_s"], float) for r in runs)
    assert not list(gate_lock._lock_dir().glob("light*.lock"))


def test_gate1_weight_comes_from_the_release_worktree_and_a_slow_light_gate_warns(tmp_path: Path, monkeypatch, capsys):
    from lib.gate_times import last_runs
    feature, release = tmp_path / "feat", tmp_path / "rel"
    for tree, weight in ((feature, "light"), (release, "heavy")):
        (tree / "scripts").mkdir(parents=True)
        (tree / ".release.json").write_text(json.dumps({"gate_weight": weight}))
    precheck = feature / "scripts" / "precheck.sh"
    precheck.write_text("#!/bin/sh\nexit 0\n")
    precheck.chmod(0o755)
    monkeypatch.setattr(ship_mod, "LIGHT_WARN_SECS", 0.0)
    assert ship_mod._run_precheck(feature, weight_tree=release) == 0
    assert "light Gate 1 ran" not in capsys.readouterr().err
    assert ship_mod._run_precheck(feature) == 0
    assert "light Gate 1 ran" in capsys.readouterr().err
    assert [r["weight"] for r in last_runs(2)] == ["heavy", "light"]
