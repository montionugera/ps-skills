"""init_work_refined_backlog: atomic claim of F-NNN + per-feature worktree (D11/SR-1/D12)."""
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lib.git_ops import GitError
from scripts.init_work_new_release import new_release
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
import scripts.init_work_refined_backlog as claim_mod
from scripts.init_work_refined_backlog import (
    claim_feature,
    resume_feature,
    AlreadyClaimedError,
    NoFreeFeatureError,
    NotClaimedError,
    NoReleaseInProgressError,
    WipLimitError,
)
from scripts.unclaim import unclaim_feature


def _setup_feature(repo: Path, title: str = "X") -> dict:
    """Open a release (so the _release worktree exists), capture+promote one idea."""
    idea = new_idea(repo, title=title)
    return promote_idea_to_refined(repo, idea["id"], allow_empty_spec=True)


def test_claim_creates_worktree_with_marker(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    result = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    assert Path(result["worktree"]).is_dir()
    assert result["feature"] == feat["id"]
    assert result["branch"] == f"feat/{feat['id']}"


def test_claim_writes_marker_in_git_worktree_metadata(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    result = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt_dir = Path(result["worktree"]).name  # <F-id>-<slug>
    marker = tmp_repo_with_release / ".git" / "worktrees" / wt_dir / "working-feature.json"
    assert marker.exists()
    marker_data = json.loads(marker.read_text())
    assert marker_data["feature"] == feat["id"]
    assert marker_data["owner"] == fixed_owner


def test_claim_updates_claims_json(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    claims = json.loads(
        (tmp_repo_with_release / ".claude" / "state" / "claims.json").read_text()
    )
    assert feat["id"] in claims
    assert claims[feat["id"]]["owner"] == fixed_owner


def test_claim_marks_feature_status_claimed(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    # Read the catalog in the _RELEASE worktree (not the main checkout).
    wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    cat = json.loads((wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    entry = next(e for e in cat if e["id"] == feat["id"])
    assert entry["status"] == "claimed"
    assert entry["claimed_by"] == fixed_owner

    # _release worktree must be clean (no stray .lock / .tmp, commit landed).
    porcelain = subprocess.run(
        ["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True
    )
    assert porcelain.stdout.strip() == ""


def test_claim_collision_raises_already_claimed(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    with pytest.raises(AlreadyClaimedError):
        claim_feature(tmp_repo_with_release, feat["id"], owner="another-owner")


def test_claim_next_picks_first_unclaimed(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    for t in ["A", "B", "C"]:
        idea = new_idea(tmp_repo_with_release, title=t)
        promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim_feature(tmp_repo_with_release, "F-001", owner=fixed_owner)
    result = claim_feature(tmp_repo_with_release, None, owner="other", select_next=True)
    assert result["feature"] == "F-002"


def test_claim_next_with_no_unclaimed_raises(tmp_repo_with_release: Path, fixed_owner: str):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)
    claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    with pytest.raises(NoFreeFeatureError):
        claim_feature(tmp_repo_with_release, None, owner="other", select_next=True)


def test_claim_refuses_when_no_release_in_progress(tmp_repo_with_release: Path, fixed_owner: str):
    # No new_release() -> .release.json.in_progress is False (fixture default).
    # Release check happens before feature lookup, so no feature need exist.
    with pytest.raises(NoReleaseInProgressError):
        claim_feature(tmp_repo_with_release, "F-001", owner=fixed_owner)


# --- Transactional claim (audit A4) ------------------------------------------


def test_worktree_creation_failure_rolls_back_claim(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """A failed worktree creation must leave NO half-state: no claims.json entry,
    catalog untouched — and a subsequent claim of the same feature succeeds."""
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)

    def boom(*args, **kwargs):
        raise GitError("simulated: git worktree add failed")

    monkeypatch.setattr(claim_mod, "add_worktree_new_branch", boom)
    with pytest.raises(GitError):
        claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)

    claims = json.loads(
        (tmp_repo_with_release / ".claude" / "state" / "claims.json").read_text()
    )
    assert feat["id"] not in claims, "claims.json entry must be rolled back"

    wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    cat = json.loads((wt / ".claude" / "refined_backlog" / "_catalog.json").read_text())
    entry = next(e for e in cat if e["id"] == feat["id"])
    assert entry["status"] == "open", "catalog must be unchanged after a failed claim"

    # No half-state left behind: retrying (with the real git op) must succeed.
    monkeypatch.undo()
    result = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    assert Path(result["worktree"]).is_dir()


def test_concurrent_double_claim_yields_exactly_one_winner(
    tmp_repo_with_release: Path,
):
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)

    results: list[dict] = []
    losers: list[Exception] = []

    def attempt(owner: str) -> None:
        try:
            results.append(claim_feature(tmp_repo_with_release, feat["id"], owner=owner))
        except AlreadyClaimedError as e:
            losers.append(e)

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(attempt, ["owner-a", "owner-b"]))

    assert len(results) == 1, f"exactly one claim must win, got {len(results)}"
    assert len(losers) == 1
    claims = json.loads(
        (tmp_repo_with_release / ".claude" / "state" / "claims.json").read_text()
    )
    assert claims[feat["id"]]["owner"] == results[0]["owner"]


def test_main_reports_git_error_cleanly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """A GitError inside claim must exit 1 with an ERROR line, not a traceback."""
    new_release(tmp_repo_with_release, version="1.1")
    feat = _setup_feature(tmp_repo_with_release)

    def boom(*args, **kwargs):
        raise GitError("simulated: git worktree add failed")

    monkeypatch.setattr(claim_mod, "add_worktree_new_branch", boom)
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr("sys.argv", ["init_work_refined_backlog.py", feat["id"]])
    assert claim_mod.main() == 1
    err = capsys.readouterr().err
    assert "ERROR: GitError" in err


# --- --resume F-NNN (audit B2) ------------------------------------------------


def _read_marker(repo: Path, worktree: Path) -> dict:
    return json.loads(
        (repo / ".git" / "worktrees" / Path(worktree).name / "working-feature.json").read_text()
    )


def _read_claims(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "state" / "claims.json").read_text())


def _release_catalog_path(repo: Path) -> Path:
    return repo / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"


def _release_catalog_entry(repo: Path, feature_id: str) -> dict:
    cat = json.loads(_release_catalog_path(repo).read_text())
    return next(e for e in cat if e["id"] == feature_id)


def test_resume_rewrites_owner_in_marker_and_claims(tmp_repo_with_release: Path):
    """Case (a): worktree + marker intact — resume re-owns to the current session."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner="old-session")

    result = resume_feature(repo, feat["id"], owner="new-session")
    assert result["worktree"] == claimed["worktree"]
    assert result["recreated"] is False

    assert _read_marker(repo, Path(result["worktree"]))["owner"] == "new-session"
    assert _read_claims(repo)[feat["id"]]["owner"] == "new-session"
    entry = _release_catalog_entry(repo, feat["id"])
    assert entry["status"] == "claimed"
    assert entry["claimed_by"] == "new-session"


def test_resume_heals_missing_claims_entry(tmp_repo_with_release: Path):
    """Catalog-only drift: claimed in the catalog but absent from claims.json."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claim_feature(repo, feat["id"], owner="old-session")
    # Simulate the observed drift: ledger lost the entry entirely.
    (repo / ".claude" / "state" / "claims.json").write_text("{}")

    result = resume_feature(repo, feat["id"], owner="new-session")
    claims = _read_claims(repo)
    assert feat["id"] in claims, "resume must recreate the missing ledger entry"
    assert claims[feat["id"]]["owner"] == "new-session"
    assert claims[feat["id"]]["worktree"] == result["worktree"]


def test_resume_recreates_deleted_worktree_keeping_commits(tmp_repo_with_release: Path):
    """Case (b): worktree dir deleted out-of-band, branch survives — recreate the
    worktree ON that branch with prior commits intact."""
    import shutil

    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner="old-session")
    wt_path = Path(claimed["worktree"])

    # Commit real work on the feature branch, then lose the worktree (drift).
    (wt_path / "work.txt").write_text("in-flight work\n")
    subprocess.run(["git", "add", "."], cwd=wt_path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "wip"], cwd=wt_path, check=True, capture_output=True
    )
    shutil.rmtree(wt_path)

    result = resume_feature(repo, feat["id"], owner="new-session")
    assert result["recreated"] is True
    new_wt = Path(result["worktree"])
    assert new_wt.is_dir()
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=new_wt, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert branch == f"feat/{feat['id']}"
    assert (new_wt / "work.txt").read_text() == "in-flight work\n", "prior commits must survive"
    assert _read_marker(repo, new_wt)["owner"] == "new-session"
    assert _read_claims(repo)[feat["id"]]["owner"] == "new-session"
    assert _release_catalog_entry(repo, feat["id"])["status"] == "claimed"


def test_resume_recreates_branch_and_worktree_when_both_gone(tmp_repo_with_release: Path):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner="old-session")

    subprocess.run(
        ["git", "worktree", "remove", "--force", claimed["worktree"]],
        cwd=repo, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "branch", "-D", claimed["branch"]], cwd=repo, check=True, capture_output=True
    )

    result = resume_feature(repo, feat["id"], owner="new-session")
    assert result["recreated"] is True
    new_wt = Path(result["worktree"])
    assert new_wt.is_dir()
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=new_wt, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert branch == claimed["branch"]
    assert _read_claims(repo)[feat["id"]]["owner"] == "new-session"


def test_resume_refuses_feature_not_claimed(tmp_repo_with_release: Path):
    """Case (c): status != claimed — clear error pointing at plain claim."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)  # status: open, never claimed
    with pytest.raises(NotClaimedError) as exc:
        resume_feature(repo, feat["id"], owner="new-session")
    assert "claim" in str(exc.value).lower()


# --- B-1: unclaim → re-claim re-attaches the surviving branch -----------------


def _commit_work(worktree: Path, name: str = "work.txt") -> None:
    (worktree / name).write_text("in-flight work\n")
    subprocess.run(["git", "add", "."], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-m", "wip"], cwd=worktree, check=True, capture_output=True)


def _branch_exists(repo: Path, name: str) -> bool:
    cp = subprocess.run(["git", "rev-parse", "--verify", name], cwd=repo, capture_output=True)
    return cp.returncode == 0


def test_reclaim_after_unclaim_reattaches_existing_branch(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
):
    """claim → commit → unclaim keeps feat/F-NNN; the NEXT claim must re-attach
    to that branch (prior commits intact) instead of dying on 'already exists'."""
    from scripts.unclaim import unclaim_feature

    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    _commit_work(Path(claimed["worktree"]))
    unclaim_feature(repo, feat["id"])
    assert _branch_exists(repo, claimed["branch"])  # unclaim keeps the branch

    result = claim_feature(repo, feat["id"], owner="second-session")
    assert result["reattached"] is True
    new_wt = Path(result["worktree"])
    assert new_wt.is_dir()
    assert (new_wt / "work.txt").read_text() == "in-flight work\n", "prior commits must survive"
    assert "re-attached" in capsys.readouterr().err
    claims = _read_claims(repo)
    assert claims[feat["id"]]["owner"] == "second-session"


def test_rollback_after_reattach_keeps_preexisting_branch(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """A failure AFTER re-attaching must remove the worktree but NOT delete the
    pre-existing branch — the claim didn't create it, so it must not destroy it."""
    from scripts.unclaim import unclaim_feature

    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    _commit_work(Path(claimed["worktree"]))
    unclaim_feature(repo, feat["id"])

    orig_write_text = Path.write_text

    def boom(self, *args, **kwargs):
        if self.name == "working-feature.json":
            raise OSError("simulated: marker write failed")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(OSError):
        claim_feature(repo, feat["id"], owner="second-session")
    monkeypatch.undo()

    assert not Path(claimed["worktree"]).exists(), "worktree must be torn down"
    assert _branch_exists(repo, claimed["branch"]), "pre-existing branch must be KEPT"
    assert feat["id"] not in _read_claims(repo), "ledger row must be rolled back"


# --- M-1: rollback covers the catalog step ------------------------------------


def test_catalog_step_failure_rolls_back_everything(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """A CatalogEntryNotFoundError in the catalog mutate/commit step must tear
    down the worktree, the self-created branch, and the ledger row — no
    half-state that wedges the feature."""
    from lib.catalog import CatalogEntryNotFoundError

    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    slug_wt = repo / ".claude" / "worktrees"

    def boom(*args, **kwargs):
        raise CatalogEntryNotFoundError(feat["id"], Path("catalog"))

    monkeypatch.setattr(claim_mod, "update_entry", boom)
    with pytest.raises(CatalogEntryNotFoundError):
        claim_feature(repo, feat["id"], owner=fixed_owner)

    assert not list(slug_wt.glob(f"{feat['id']}-*")), "worktree must be torn down"
    assert not _branch_exists(repo, f"feat/{feat['id']}"), "self-created branch must be deleted"
    assert feat["id"] not in _read_claims(repo), "ledger row must be rolled back"

    # No half-state left: retrying with the real catalog step must succeed.
    monkeypatch.undo()
    result = claim_feature(repo, feat["id"], owner=fixed_owner)
    assert Path(result["worktree"]).is_dir()


# --- m-3: marker-write failure exercises the teardown branch -------------------


def test_marker_write_failure_tears_down_worktree_and_branch(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """Fail at the MARKER WRITE step (after the worktree/branch exist): the
    rollback must remove the worktree AND the self-created branch, and the
    ledger must have no row."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)

    orig_write_text = Path.write_text

    def boom(self, *args, **kwargs):
        if self.name == "working-feature.json":
            raise OSError("simulated: marker write failed")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(OSError):
        claim_feature(repo, feat["id"], owner=fixed_owner)
    monkeypatch.undo()

    wt_root = repo / ".claude" / "worktrees"
    assert not list(wt_root.glob(f"{feat['id']}-*")), "worktree must be torn down"
    assert not _branch_exists(repo, f"feat/{feat['id']}"), "self-created branch must be deleted"
    assert feat["id"] not in _read_claims(repo), "ledger row must be rolled back"


# --- M-2: dirty _release worktree still gets committed (crashed-commit heal) ---


def test_resume_commits_crashed_catalog_mutation(tmp_repo_with_release: Path):
    """Simulate a previous resume that crashed between the catalog mutation and
    the commit: the entry already says claimed_by=<owner> but the _release
    worktree is dirty. Re-running resume must commit the dangling change."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claim_feature(repo, feat["id"], owner="old-session")

    # Crash simulation: mutate the catalog ON DISK (no commit) — exactly the
    # state a kill between update_entry and the commit leaves behind.
    wt = repo / ".claude" / "worktrees" / "_release"
    cat_path = wt / ".claude" / "refined_backlog" / "_catalog.json"
    cat = json.loads(cat_path.read_text())
    next(e for e in cat if e["id"] == feat["id"])["claimed_by"] = "new-session"
    cat_path.write_text(json.dumps(cat, indent=2) + "\n")
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=wt,
                           capture_output=True, text=True).stdout.strip()
    assert dirty, "precondition: the _release worktree must be dirty"

    resume_feature(repo, feat["id"], owner="new-session")

    porcelain = subprocess.run(["git", "status", "--porcelain"], cwd=wt,
                               capture_output=True, text=True).stdout.strip()
    assert porcelain == "", "resume must commit the crashed catalog mutation"
    assert _release_catalog_entry(repo, feat["id"])["claimed_by"] == "new-session"


# --- m-2: dirty resume warns loudly ---------------------------------------------


def test_dirty_resume_warns_about_previous_owners_changes(
    tmp_repo_with_release: Path, capsys
):
    """Resuming a worktree that has uncommitted changes from the previous owner
    must print a loud warning naming them (no --force required — just warn)."""
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner="old-session")
    (Path(claimed["worktree"]) / "half-done.txt").write_text("uncommitted\n")

    result = resume_feature(repo, feat["id"], owner="new-session")
    assert result["owner"] == "new-session"  # resume still succeeds

    err = capsys.readouterr().err
    assert "uncommitted" in err.lower()
    assert "half-done.txt" in err, "the warning must list the dirty files"


def test_claim_main_reports_unknown_feature_cleanly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """CLI surface (A6): a typo'd feature id exits 1 with an ERROR line, no traceback."""
    import sys as _sys
    new_release(tmp_repo_with_release, version="1.1")
    monkeypatch.chdir(tmp_repo_with_release)
    monkeypatch.setattr(_sys, "argv", ["init_work_refined_backlog.py", "F-999"])
    assert claim_mod.main() == 1
    err = capsys.readouterr().err
    assert "F-999" in err
    assert "Traceback" not in err


def test_claim_shipped_feature_without_reopen_refuses(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)

    # Mark shipped in catalog
    cat = _release_catalog_path(repo)
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["release_version"] = "1.1"
            e["shipped_sha"] = "abcdef"
    cat.write_text(json.dumps(entries))

    with pytest.raises(RuntimeError, match="has already shipped.*--reopen"):
        claim_feature(repo, feat["id"], owner="new-owner")


def test_claim_reopen_shipped_feature_success(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    wt = Path(claimed["worktree"])

    # Make commit and mark shipped
    (wt / "file.txt").write_text("done\n")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat: done"], cwd=wt, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt).decode().strip()

    cat = _release_catalog_path(repo)
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["release_version"] = "1.1"
            e["shipped_sha"] = head_sha
    cat.write_text(json.dumps(entries))

    # Remove the worktree to simulate post-ship teardown
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=True)
    assert not wt.exists()

    # Reopen
    result = claim_feature(repo, feat["id"], owner="new-session", reopen=True)
    assert result["reopened"] is True
    assert wt.is_dir()
    assert (wt / "file.txt").read_text() == "done\n"

    # Catalog status MUST remain "shipped"
    entry = _release_catalog_entry(repo, feat["id"])
    assert entry["status"] == "shipped"

    # Marker has reopened: True
    marker = _read_marker(repo, wt)
    assert marker["reopened"] is True
    assert marker["owner"] == "new-session"


def test_claim_reopen_promoted_feature_refused(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)

    cat = _release_catalog_path(repo)
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "promoted"
    cat.write_text(json.dumps(entries))

    with pytest.raises(RuntimeError, match="already been promoted"):
        claim_feature(repo, feat["id"], owner="new-session", reopen=True)


def test_claim_reopen_open_feature_refused(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)

    with pytest.raises(RuntimeError, match="status 'open', not 'shipped'"):
        claim_feature(repo, feat["id"], owner="new-session", reopen=True)



# ── needs_sync hint (a fresh claim is cut from main; spec/plan live on release/<v>) ──

def test_fresh_claim_reports_needs_sync_when_release_is_ahead(
    tmp_repo_with_release: Path, fixed_owner: str
):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    result = claim_feature(repo, feat["id"], owner=fixed_owner)
    # The feature's own spec/plan were committed on release/1.1, not main.
    assert result["needs_sync"] is True
    assert result["release_ahead"] > 0
    assert result["next"][0] == "psrw sync"
    assert result["plan"].endswith(f"/.claude/refined_backlog/{feat['id']}-x/plan.md")
    assert result["plan"].startswith(result["worktree"])


def test_needs_sync_is_false_right_after_sync(tmp_repo_with_release: Path, fixed_owner: str):
    from scripts.epic import epic_sync
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    epic_sync(Path(claimed["worktree"]))

    assert claim_mod.release_ahead(repo, claimed["branch"]) == 0
    resumed = resume_feature(repo, feat["id"], owner=fixed_owner)
    assert resumed["needs_sync"] is False
    assert resumed["release_ahead"] == 0
    assert "psrw sync" not in resumed["next"]


def test_resume_of_unsynced_claim_reports_needs_sync(
    tmp_repo_with_release: Path, fixed_owner: str
):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claim_feature(repo, feat["id"], owner=fixed_owner)
    resumed = resume_feature(repo, feat["id"], owner=fixed_owner)
    assert resumed["needs_sync"] is True
    assert resumed["release_ahead"] > 0


def test_reopen_never_reports_needs_sync(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    wt = Path(claimed["worktree"])
    cat = _release_catalog_path(repo)
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feat["id"]:
            e["status"] = "shipped"
            e["release_version"] = "1.1"
    cat.write_text(json.dumps(entries))
    subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=repo, check=True)

    result = claim_feature(repo, feat["id"], owner="new-session", reopen=True)
    assert result["needs_sync"] is False
    assert result["release_ahead"] == 0


def test_release_ahead_is_zero_without_release_or_branch(tmp_repo_with_release: Path):
    repo = tmp_repo_with_release
    # No release in progress: never raises, reports 0.
    assert claim_mod.release_ahead(repo, "feat/F-001") == 0
    new_release(repo, version="1.1")
    # Release in progress but the branch does not exist: never raises, reports 0.
    assert claim_mod.release_ahead(repo, "feat/F-404") == 0


def _run_claim_main(monkeypatch, repo: Path, *argv: str) -> int:
    import sys as _sys
    monkeypatch.chdir(repo)
    monkeypatch.setattr(_sys, "argv", ["init_work_refined_backlog.py", *argv])
    return claim_mod.main()


def test_claim_cli_prints_sync_hint_only_when_needed(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    from scripts.epic import epic_sync
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)

    assert _run_claim_main(monkeypatch, repo, feat["id"]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out.splitlines()[0])
    assert payload["needs_sync"] is True
    assert "psrw sync" in out
    assert "(reads " not in out, "the old <worktree>/plan.md pointer must be gone"
    assert payload["plan"] in out

    epic_sync(Path(payload["worktree"]))
    assert _run_claim_main(monkeypatch, repo, "--resume", feat["id"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out.splitlines()[0])["needs_sync"] is False
    assert "psrw sync" not in out


def test_resume_by_another_owner_after_sync_is_not_needs_sync(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """The resume's own catalog commit on release/<v> must not count as 'ahead'."""
    from scripts.epic import epic_sync
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    feat = _setup_feature(repo)
    claimed = claim_feature(repo, feat["id"], owner=fixed_owner)
    epic_sync(Path(claimed["worktree"]))

    resumed = resume_feature(repo, feat["id"], owner="other-session")
    assert resumed["needs_sync"] is False
    assert resumed["release_ahead"] == 0


# --- WIP cap (PSRW_MAX_WIP) ---------------------------------------------------


def _setup_features(repo: Path, count: int) -> list:
    new_release(repo, version="1.1")
    return [_setup_feature(repo, title=f"Wip {i}") for i in range(count)]


def _set_catalog_status(repo: Path, feature_id: str, status: str) -> None:
    cat = _release_catalog_path(repo)
    entries = json.loads(cat.read_text())
    for e in entries:
        if e["id"] == feature_id:
            e["status"] = status
    cat.write_text(json.dumps(entries))


def _ledger(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "state" / "claims.json").read_text())


def test_claim_refused_at_default_wip_cap_naming_claimed_features(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    repo = tmp_repo_with_release
    monkeypatch.delenv("PSRW_MAX_WIP", raising=False)
    feats = _setup_features(repo, 4)
    for f in feats[:3]:
        claim_feature(repo, f["id"], owner=fixed_owner)

    with pytest.raises(WipLimitError) as exc:
        claim_feature(repo, feats[3]["id"], owner=fixed_owner)

    msg = str(exc.value)
    for f in feats[:3]:
        assert f["id"] in msg
    assert "ship or unclaim one first" in msg
    # A refused claim leaves no half-state.
    assert feats[3]["id"] not in _ledger(repo)
    assert not list((repo / ".claude" / "worktrees").glob(f"{feats[3]['id']}-*"))


def test_claim_next_also_respects_wip_cap(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    with pytest.raises(WipLimitError):
        claim_feature(repo, None, owner=fixed_owner, select_next=True)


def test_wip_cap_ignores_stale_ledger_rows_of_shipped_features(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """The ledger keeps rows for shipped/promoted features; only live work counts."""
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "2")
    feats = _setup_features(repo, 3)
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    claim_feature(repo, feats[1]["id"], owner=fixed_owner)
    _set_catalog_status(repo, feats[0]["id"], "shipped")

    assert claim_feature(repo, feats[2]["id"], owner=fixed_owner)["feature"] == feats[2]["id"]


def test_wip_cap_counts_catalog_claims_missing_from_ledger(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """Catalog-only drift (audit B2) is still claimed work."""
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    _set_catalog_status(repo, feats[0]["id"], "claimed")
    with pytest.raises(WipLimitError, match=feats[0]["id"]):
        claim_feature(repo, feats[1]["id"], owner=fixed_owner)


def test_wip_cap_counts_inflight_claim_not_yet_in_catalog(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """A racing claim has its ledger row before the catalog says 'claimed'."""
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    claims_file = repo / ".claude" / "state" / "claims.json"
    claims_file.parent.mkdir(parents=True, exist_ok=True)
    claims_file.write_text(json.dumps({feats[0]["id"]: {"owner": "racer"}}))

    with pytest.raises(WipLimitError, match=feats[0]["id"]):
        claim_feature(repo, feats[1]["id"], owner=fixed_owner)


def test_wip_cap_holds_under_concurrent_claims(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    won, refused = [], []

    def attempt(feature_id: str) -> None:
        try:
            won.append(claim_feature(repo, feature_id, owner=fixed_owner))
        except WipLimitError as exc:
            refused.append(exc)

    with ThreadPoolExecutor(max_workers=2) as ex:
        list(ex.map(attempt, [f["id"] for f in feats]))

    assert len(won) == 1
    assert len(refused) == 1


def test_unclaim_frees_a_wip_slot(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    unclaim_feature(repo, feats[0]["id"])
    assert claim_feature(repo, feats[1]["id"], owner=fixed_owner)["feature"] == feats[1]["id"]


def test_resume_and_reopen_are_not_capped(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """Neither adds new work: resume re-owns a claim, reopen fixes shipped work."""
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    _set_catalog_status(repo, feats[1]["id"], "shipped")

    assert resume_feature(repo, feats[0]["id"], owner="other")["feature"] == feats[0]["id"]
    assert claim_feature(repo, feats[1]["id"], owner="other", reopen=True)["reopened"] is True


@pytest.mark.parametrize("raw,allowed", [("0", 2), ("-1", 2), ("1", 1)])
def test_max_wip_env_controls_the_cap(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, raw: str, allowed: int
):
    """0 or negative disables the cap."""
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", raw)
    feats = _setup_features(repo, 2)
    claimed = 0
    for f in feats:
        try:
            claim_feature(repo, f["id"], owner=fixed_owner)
            claimed += 1
        except WipLimitError:
            pass
    assert claimed == allowed


@pytest.mark.parametrize(
    "raw,expected", [("nonsense", 3), ("", 3), ("5", 5), ("0", 0), ("-1", -1)]
)
def test_max_wip_value(monkeypatch, raw: str, expected: int):
    monkeypatch.setenv("PSRW_MAX_WIP", raw)
    assert claim_mod._max_wip() == expected


def test_main_reports_wip_limit_cleanly(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    repo = tmp_repo_with_release
    monkeypatch.setenv("PSRW_MAX_WIP", "1")
    feats = _setup_features(repo, 2)
    claim_feature(repo, feats[0]["id"], owner=fixed_owner)
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.argv", ["init_work_refined_backlog.py", feats[1]["id"]])
    assert claim_mod.main() == 1
    assert "ERROR: WipLimitError" in capsys.readouterr().err


def _set_release_json_max_wip(path: Path, value) -> None:
    data = json.loads(path.read_text())
    data["max_wip"] = value
    path.write_text(json.dumps(data, indent=2) + "\n")


def test_release_json_max_wip_allows_per_repo_override(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    repo = tmp_repo_with_release
    monkeypatch.delenv("PSRW_MAX_WIP", raising=False)
    feats = _setup_features(repo, 6)
    _set_release_json_max_wip(repo / ".claude" / "worktrees" / "_release" / ".release.json", 5)

    for f in feats[:5]:
        claim_feature(repo, f["id"], owner=fixed_owner)
    with pytest.raises(WipLimitError, match=r"limit 5"):
        claim_feature(repo, feats[5]["id"], owner=fixed_owner)


def test_max_wip_precedence_env_over_release_json_over_default(
    tmp_repo_with_release: Path, monkeypatch
):
    repo = tmp_repo_with_release
    new_release(repo, version="1.1")
    main_rj = repo / ".release.json"
    rel_rj = repo / ".claude" / "worktrees" / "_release" / ".release.json"

    monkeypatch.delenv("PSRW_MAX_WIP", raising=False)
    assert claim_mod._max_wip(repo) == 3

    # main .release.json fallback when _release doesn't specify max_wip
    _set_release_json_max_wip(main_rj, 4)
    assert claim_mod._max_wip(repo) == 4

    # _release/.release.json overrides main .release.json
    _set_release_json_max_wip(rel_rj, 5)
    assert claim_mod._max_wip(repo) == 5

    # PSRW_MAX_WIP env overrides .release.json
    monkeypatch.setenv("PSRW_MAX_WIP", "2")
    assert claim_mod._max_wip(repo) == 2

    # 0 or negative in .release.json disables cap (same semantics as env)
    monkeypatch.delenv("PSRW_MAX_WIP", raising=False)
    _set_release_json_max_wip(rel_rj, 0)
    assert claim_mod._max_wip(repo) == 0
    _set_release_json_max_wip(rel_rj, -1)
    assert claim_mod._max_wip(repo) == -1

    # Junk env falls through to .release.json max_wip
    _set_release_json_max_wip(rel_rj, 5)
    monkeypatch.setenv("PSRW_MAX_WIP", "nonsense")
    assert claim_mod._max_wip(repo) == 5

    # Invalid types in .release.json (bool, float, str, None) fall back to DEFAULT_MAX_WIP
    monkeypatch.delenv("PSRW_MAX_WIP", raising=False)
    for bad in (True, False, 5.5, "5", None):
        _set_release_json_max_wip(rel_rj, bad)
        assert claim_mod._max_wip(repo) == 3, f"expected default 3 for {bad!r}"
