"""promote_release: Gate 2 + squash merge → main + auto-cleanup."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts.epic import epic_fanout, epic_open
from scripts.init_work_new_release import new_release
from scripts.new_idea import new_idea
from scripts.promote_idea_to_refined import promote_idea_to_refined
from scripts.init_work_refined_backlog import claim_feature
from scripts.ship_current_work_to_release import ship_current_work
from scripts.promote_release import (
    promote_release, NoReleaseInProgressError, Gate2FailedError, EpicGateError, cleanup,
)


def _gate2_marker(repo: Path) -> Path:
    """Absolute marker path the integration.sh stub touches when it actually runs.

    Lives OUTSIDE the repo so it survives promote's auto-cleanup (which removes
    the _release worktree the gate executes in).
    """
    return repo.parent / "gate2-ran.marker"


def _setup_and_ship_feature(tmp_repo_with_release: Path, fixed_owner: str, title: str = "F",
                            with_integration: bool = True):
    """Helper: open release, claim+ship one feature, return repo + feature_id.

    Gate stubs are committed on main BEFORE the release branch is cut so that
    release/<v> (and therefore the _release worktree Gate 2 executes in)
    actually contains them.
    """
    (tmp_repo_with_release / "scripts").mkdir(exist_ok=True)
    (tmp_repo_with_release / "scripts" / "precheck.sh").write_text("#!/bin/sh\nexit 0\n")
    (tmp_repo_with_release / "scripts" / "precheck.sh").chmod(0o755)
    if with_integration:
        marker = _gate2_marker(tmp_repo_with_release)
        (tmp_repo_with_release / "scripts" / "integration.sh").write_text(
            f'#!/bin/sh\ntouch "{marker}"\nexit 0\n'
        )
        (tmp_repo_with_release / "scripts" / "integration.sh").chmod(0o755)
    subprocess.run(["git", "add", "scripts/"], cwd=tmp_repo_with_release, check=True)
    subprocess.run(["git", "commit", "-m", "stubs"], cwd=tmp_repo_with_release, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=tmp_repo_with_release, check=True, capture_output=True)
    new_release(tmp_repo_with_release, version="1.1")
    idea = new_idea(tmp_repo_with_release, title=title)
    feat = promote_idea_to_refined(tmp_repo_with_release, idea["id"], allow_empty_spec=True)
    claim = claim_feature(tmp_repo_with_release, feat["id"], owner=fixed_owner)
    wt = Path(claim["worktree"])
    (wt / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=wt, check=True, capture_output=True)
    ship_current_work(wt)
    return feat


# ── G-E3: the epic completeness-and-freshness gate at promote time ─────────────


def _epic_invocation_marker(repo: Path) -> Path:
    """Absolute path OUTSIDE the repo — survives promote's auto-cleanup and the
    epic-check hook's own copy-into-epic_dir dance, so counting its lines is a
    reliable count of how many times the hook actually RAN (the epic_dir the
    hook writes into gets overwritten each run — see run_epic_check)."""
    return repo.parent / "epic-check-invocations.marker"


def _scaffold_gates(repo: Path, *, integration: bool = True, epic_check: str | None = None) -> None:
    """Commit Gate 1/2 (+ optionally epic-check.sh) on main BEFORE cutting
    branches, same pattern as _setup_and_ship_feature's stubs."""
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    (scripts_dir / "precheck.sh").write_text("#!/bin/sh\nexit 0\n")
    (scripts_dir / "precheck.sh").chmod(0o755)
    if integration:
        (scripts_dir / "integration.sh").write_text("#!/bin/sh\nexit 0\n")
        (scripts_dir / "integration.sh").chmod(0o755)
    if epic_check is not None:
        (scripts_dir / "epic-check.sh").write_text(epic_check)
        (scripts_dir / "epic-check.sh").chmod(0o755)
    subprocess.run(["git", "add", "scripts/"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "stubs"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)


def _open_epic_and_fanout(repo: Path, slices: list[str], title: str = "Cap the risk"):
    epic = epic_open(repo, title)
    epic_id = epic["epic"]["id"]
    fan = epic_fanout(repo, epic_id, slices)
    return epic_id, fan["ideas"]


def _ship_idea_as_feature(repo: Path, idea_id: str, owner: str, filename: str = "f.txt") -> dict:
    """Promote an idea to refined, claim it, commit a file, and ship it."""
    feat = promote_idea_to_refined(repo, idea_id, allow_empty_spec=True)
    claim = claim_feature(repo, feat["id"], owner=owner)
    wt = Path(claim["worktree"])
    (wt / filename).write_text("x")
    subprocess.run(["git", "add", "."], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", f"feat: {feat['id']}"], cwd=wt, check=True, capture_output=True)
    ship_current_work(wt)
    return feat


def test_promote_refuses_when_a_slice_is_unrefined(tmp_repo_with_release: Path, fixed_owner: str):
    """F1, the failure this whole design exists to kill: a feature ships into
    the release while a sibling slice of its epic is still an unrefined idea."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["slice one", "slice two"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)
    # ideas[1] is left unrefined — the epic is incomplete for 1.1.

    with pytest.raises(EpicGateError) as exc:
        promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert ideas[1]["id"] in str(exc.value)
    assert epic_id in str(exc.value)

    # Refused BEFORE anything merged to main.
    log = subprocess.run(["git", "log", "main", "--oneline"], cwd=repo,
                         capture_output=True, text=True).stdout
    assert "release 1.1" not in log.lower()


def _release_epic_catalog(repo: Path) -> Path:
    """The populated epic catalog — it lives in the _release worktree while a
    release is in progress, not in the main checkout."""
    return (repo / ".claude" / "worktrees" / "_release" / ".claude"
            / "epic_backlog" / "_catalog.json")


def _rewrite_release_epic_catalog(repo: Path, epic_id: str, **fields) -> None:
    """Hand-edit one epic entry on release/<v> and commit it, simulating a state
    G-E3 has to cope with (a drifted id, an in-flight verification, ...)."""
    cat = _release_epic_catalog(repo)
    entries = json.loads(cat.read_text())
    if fields:
        for e in entries:
            if e["id"] == epic_id:
                e.update(fields)
    else:  # no fields == delete the entry (drift)
        entries = [e for e in entries if e["id"] != epic_id]
    cat.write_text(json.dumps(entries, indent=2) + "\n")
    wt = repo / ".claude" / "worktrees" / "_release"
    subprocess.run(["git", "add", "-A"], cwd=wt, check=True)
    subprocess.run(["git", "commit", "-m", f"test: doctor {epic_id}"], cwd=wt,
                   check=True, capture_output=True)


def test_promote_reruns_the_check_when_verified_sha_is_stale(tmp_repo_with_release: Path, fixed_owner: str):
    """An unrelated ship after verification must re-trigger the check —
    otherwise 'verified' is a stale label at the only moment it matters.

    The negative half of this assertion lives in the test below: without it,
    `== 2` passes even when the gate re-runs unconditionally (which it did,
    because the freshness fast path could never fire — see
    promote_release._verification_is_fresh)."""
    repo = tmp_repo_with_release
    marker = _epic_invocation_marker(repo)
    _scaffold_gates(repo, integration=False,
                    epic_check=f'#!/bin/sh\necho ran >> "{marker}"\nexit 0\n')
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)  # completes + verifies the epic at ship time (G-E2)
    assert marker.read_text().count("\n") == 1

    # Ship an unrelated (non-epic) feature — advances release/<v> HEAD, so the
    # epic's verified_sha is now stale relative to release HEAD.
    idea2 = new_idea(repo, title="Unrelated")
    _ship_idea_as_feature(repo, idea2["id"], fixed_owner, filename="g.txt")

    result = promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert result["ok"] is True
    assert marker.read_text().count("\n") == 2, "G-E3 must re-run the outcome check at the fresh HEAD"


def test_promote_skips_the_check_when_nothing_shipped_since_verification(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """The freshness FAST PATH (spec 5.3's "Pass" row). Ship-time G-E2 verifies
    at cas_sha, then psrw itself commits the CAS claim and the outcome onto
    release/<v> — so verified_sha is permanently >=2 commits behind release
    HEAD and a literal `verified_sha == HEAD` comparison never fired. The gate
    re-ran a multi-minute check for every epic on every promote."""
    repo = tmp_repo_with_release
    marker = _epic_invocation_marker(repo)
    _scaffold_gates(repo, integration=False,
                    epic_check=f'#!/bin/sh\necho ran >> "{marker}"\nexit 0\n')
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)  # G-E2 verifies at ship time
    assert marker.read_text().count("\n") == 1

    # Nothing shipped in between: the only commits on release/<v> since the
    # verified sha are psrw's own epic bookkeeping.
    result = promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert result["ok"] is True
    assert marker.read_text().count("\n") == 1, \
        "G-E3 must NOT re-run the outcome check when the promoted content is unchanged"


def test_promote_refuses_instead_of_stealing_an_in_flight_verification(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """G-E3 used force=True, which accepts 'verifying' as a source state — so it
    stole a concurrent ship-time G-E2 (or `psrw epic verify`) mid-flight and ran
    a second epic_check against the same epic, into the same epic_dir."""
    repo = tmp_repo_with_release
    marker = _epic_invocation_marker(repo)
    _scaffold_gates(repo, integration=False,
                    epic_check=f'#!/bin/sh\necho ran >> "{marker}"\nexit 0\n')
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)
    # Simulate another run holding the claim right now.
    _rewrite_release_epic_catalog(repo, epic_id, status="verifying",
                                  verifying_sha="deadbeefdeadbeef")

    with pytest.raises(EpicGateError) as exc:
        promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    msg = str(exc.value)
    assert epic_id in msg and "verifying" in msg
    assert "epic verify --force" in msg, "the refusal must name an actual way out"
    assert marker.read_text().count("\n") == 1, "the in-flight check must not be stolen"


def test_promote_warns_loudly_when_a_shipped_features_epic_is_missing(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
):
    """A drifted epic id disables G-E3 for that epic entirely — it must never do
    so silently (mirrors cleanup()'s warning for the identical condition)."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["slice one", "slice two"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)
    # ideas[1] stays unrefined: with the entry present this promote would REFUSE.
    _rewrite_release_epic_catalog(repo, epic_id)  # delete it → drift

    result = promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert result["ok"] is True
    err = capsys.readouterr().err
    assert epic_id in err and "MISSING from the epic catalog" in err


def test_promote_does_not_leave_a_split_approval_behind_when_a_later_epic_fails(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """set_split_approved is PERMANENT and has no inverse. Committing it for one
    epic and then refusing the promote over a later one left a real operator
    decision on release/<v> as the side effect of a failed attempt."""
    repo = tmp_repo_with_release
    marker = _epic_invocation_marker(repo)
    _scaffold_gates(repo, integration=False,
                    epic_check=f'#!/bin/sh\necho ran >> "{marker}"\nexit 1\n')
    new_release(repo, version="1.1")
    # E-001: incomplete (second slice never refined) → would be split-approved.
    epic_a, ideas_a = _open_epic_and_fanout(repo, ["a one", "a two"], title="Epic A")
    _ship_idea_as_feature(repo, ideas_a[0]["id"], fixed_owner, filename="a.txt")
    # E-002: complete, but its outcome check fails → refuses the whole promote.
    epic_b, ideas_b = _open_epic_and_fanout(repo, ["b one"], title="Epic B")
    _ship_idea_as_feature(repo, ideas_b[0]["id"], fixed_owner, filename="b.txt")

    with pytest.raises(EpicGateError) as exc:
        promote_release(repo, run_gate2=False, run_deploy=False, push=False,
                        use_pr=False, allow_split_epic=True)
    entries = json.loads(_release_epic_catalog(repo).read_text())
    approved = next(e for e in entries if e["id"] == epic_a)
    assert approved["split_approved_by"] is None, \
        "a permanent split approval must not survive a promote that refused"

    # ...and the refusal must not advertise an escape hatch that does nothing:
    # allow_split is consulted for INCOMPLETENESS only (spec 5.3), never for a
    # failed outcome check, so "pass --allow-split-epic to promote anyway" sent
    # the operator into another full multi-minute check for no reason.
    assert epic_b in str(exc.value)
    assert "--allow-split-epic does NOT cover this" in str(exc.value)


def test_promote_records_failed_verification_when_the_gate_itself_crashes(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch
):
    """Between the CAS win and run_and_record's own try/except, a raise left the
    epic pinned in 'verifying' forever — and GitError / lib.backlog_paths'
    NoReleaseInProgressError are not in main()'s catch tuple, so they escaped as
    raw tracebacks instead of the guaranteed `ERROR: ...` line."""
    import scripts.promote_release as pr_mod
    from lib.git_ops import GitError

    repo = tmp_repo_with_release
    marker = _epic_invocation_marker(repo)
    _scaffold_gates(repo, integration=False,
                    epic_check=f'#!/bin/sh\necho ran >> "{marker}"\nexit 0\n')
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)
    # Force a re-check (fresh verification would short-circuit), then blow up
    # inside the window between the CAS win and run_and_record.
    idea2 = new_idea(repo, title="Unrelated")
    _ship_idea_as_feature(repo, idea2["id"], fixed_owner, filename="g.txt")

    def boom(*a, **k):
        raise GitError("worktree add exploded")

    monkeypatch.setattr(pr_mod, "epic_folder_path", boom)

    with pytest.raises(EpicGateError) as exc:  # NOT a bare GitError
        promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert "GitError" in str(exc.value)

    entries = json.loads(_release_epic_catalog(repo).read_text())
    epic = next(e for e in entries if e["id"] == epic_id)
    assert epic["status"] == "failed_verification", \
        "the epic must not be left pinned in 'verifying' with no timeout"


def test_split_approval_is_permanent(tmp_repo_with_release: Path, fixed_owner: str):
    """Otherwise the operator re-approves the same split every release and the
    override decays into a rubber stamp."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["slice one", "slice two"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)
    # ideas[1] stays unrefined — epic incomplete for 1.1.

    result = promote_release(repo, run_gate2=False, run_deploy=False, push=False,
                             use_pr=False, allow_split_epic=True)
    assert result["ok"] is True

    new_release(repo, version="1.2")
    _ship_idea_as_feature(repo, ideas[1]["id"], fixed_owner, filename="h.txt")  # ship the remainder

    promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)  # must NOT raise

    epic_cat = json.loads((repo / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    epic = next(e for e in epic_cat if e["id"] == epic_id)
    assert epic["split_approved_by"] is not None


def test_split_disclosure_survives_pr_adoption(tmp_repo_with_release: Path, fixed_owner: str):
    """_create_or_adopt_pr passes pr_body only to `gh pr create`; the adopt path
    never updated an existing PR's body, so a promote that only ADOPTS an
    already-open PR must still refresh it with the split-epic disclosure."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["slice one", "slice two"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)

    gh = FakeGh({
        "create": (1, "", 'a pull request for branch "release/1.1" into branch "main" already exists'),
        "view": (0, PR_URL, ""),
    })
    result = promote_release(repo, run_gate2=False, run_deploy=False,
                             allow_split_epic=True, gh_runner=gh)
    assert result["ok"] is True
    assert result["note"] == "PR already existed"
    assert "edit" in gh.calls, "the adopt path must refresh the existing PR's body"

    edit_cmds = [c for c in gh.commands if c[2] == "edit"]
    assert edit_cmds, "gh pr edit was never invoked"
    body = edit_cmds[-1][edit_cmds[-1].index("--body") + 1]
    assert "split epic" in body.lower()
    assert epic_id in body


def test_pr_body_refresh_failure_warns_but_does_not_fail_promote(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
):
    """The adopt path's `gh pr edit` is best-effort: the PR still exists and is
    still usable, so a failed body refresh must warn, never raise."""
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({
        "create": (1, "", 'a pull request for branch "release/1.1" already exists'),
        "view": (0, PR_URL, ""),
        "edit": (1, "", "gh: could not update pull request"),
    })
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             gh_runner=gh)
    assert result["ok"] is True
    assert result["note"] == "PR already existed" and result["pr_url"] == PR_URL
    err = capsys.readouterr().err
    assert "gh pr edit failed" in err and "could not update pull request" in err


def test_missing_epic_check_script_warns_but_does_not_block(
    tmp_repo_with_release: Path, fixed_owner: str, capsys
):
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)  # no epic-check.sh at all
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)

    # Ship an unrelated feature so the epic's ship-time verified_sha (set
    # despite the missing hook — see run_epic_check) goes stale, forcing G-E3
    # to invoke run_epic_check itself.
    idea2 = new_idea(repo, title="Unrelated")
    _ship_idea_as_feature(repo, idea2["id"], fixed_owner, filename="g.txt")

    result = promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    assert result["ok"] is True  # must NOT block

    err = capsys.readouterr().err
    assert "epic_check" in err


def test_promote_auto_cleanup_archives_completed_epic(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["only slice"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)

    promote_release(repo, run_gate2=False, run_deploy=False, push=False, use_pr=False)

    epic_archive = repo / ".claude" / "epic_backlog" / "_archive" / "1.1"
    assert list(epic_archive.glob(f"{epic_id}-*")), "the epic folder must be archived"
    epic_cat = json.loads((repo / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    epic = next(e for e in epic_cat if e["id"] == epic_id)
    assert epic["status"] == "promoted"


def test_promote_cleanup_leaves_incomplete_non_split_epic_unarchived(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """Cleanup must never archive an incomplete epic that was never
    split-approved — a defensive mirror of G-E3 for a standalone
    --cleanup-only run (e.g. after an operator hand-edits the catalog)."""
    import scripts.promote_release as pr_mod
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    epic_id, ideas = _open_epic_and_fanout(repo, ["slice one", "slice two"])
    _ship_idea_as_feature(repo, ideas[0]["id"], fixed_owner)

    # Bypass G-E3 itself (already covered by the refusal test above) to reach
    # cleanup() directly with an incomplete, non-split-approved epic on main.
    monkeypatch.setattr(pr_mod, "check_epics", lambda *a, **k: None)
    promote_release(repo, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False)

    gh = FakeGh({"view": (1, "", "no pull requests found")})
    cleanup(repo, version="1.1", gh_runner=gh)

    epic_archive = repo / ".claude" / "epic_backlog" / "_archive" / "1.1"
    assert not epic_archive.exists() or not list(epic_archive.glob(f"{epic_id}-*"))
    epic_cat = json.loads((repo / ".claude" / "epic_backlog" / "_catalog.json").read_text())
    epic = next(e for e in epic_cat if e["id"] == epic_id)
    assert epic["status"] != "promoted"
    err = capsys.readouterr().err
    assert epic_id in err


def test_cleanup_commit_stages_only_bookkeeping_paths(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """Regression: --cleanup-only used `git add -A` on the main checkout and swept
    59,444 untracked build-cache files into a commit that could not be pushed."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    promote_release(repo, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False,
                    allow_backlog_only=True)

    (repo / ".claude" / "cargo-target-shared").mkdir()
    (repo / ".claude" / "cargo-target-shared" / "big.rlib").write_text("cache")
    (repo / "wip-notes.md").write_text("someone else's work")
    (repo / "README.md").write_text("edited by another session\n")
    (repo / ".claude" / "refined_backlog" / "_catalog.json").write_text("[]\n")
    before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                            capture_output=True, text=True).stdout.strip()

    cleanup(repo, version="1.1", gh_runner=FakeGh({"view": (1, "", "no pull requests found")}))

    changed = subprocess.run(["git", "diff", "--name-only", before, "HEAD"], cwd=repo, check=True,
                             capture_output=True, text=True).stdout.split()
    assert ".claude/refined_backlog/_catalog.json" in changed
    assert [f for f in changed if f.startswith(".claude/cargo-target")] == []
    assert "wip-notes.md" not in changed and "README.md" not in changed
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True,
                            capture_output=True, text=True).stdout
    assert " M README.md" in status and "?? wip-notes.md" in status


def test_cleanup_with_only_unrelated_dirt_makes_no_commit(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """Unrelated dirt alone must not reach `git commit` with nothing staged."""
    repo = tmp_repo_with_release
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    promote_release(repo, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False,
                    allow_backlog_only=True)
    gh = FakeGh({"view": (1, "", "no pull requests found")})
    cleanup(repo, version="1.1", gh_runner=gh)
    (repo / "wip-notes.md").write_text("someone else's work")
    head = lambda: subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                                  capture_output=True, text=True).stdout
    before = head()
    cleanup(repo, version="1.1", gh_runner=gh)
    assert head() == before


def test_cli_has_allow_split_epic_flag():
    from scripts.promote_release import _build_parser
    p = _build_parser()
    assert p.parse_args([]).allow_split_epic is False
    assert p.parse_args(["--allow-split-epic"]).allow_split_epic is True


def test_promote_merges_release_into_main(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    log = subprocess.run(["git", "log", "main", "--oneline"], cwd=tmp_repo_with_release, capture_output=True, text=True)
    assert "release 1.1" in log.stdout.lower() or "feat" in log.stdout.lower()


def test_promote_runs_gate2_when_requested(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    marker = _gate2_marker(tmp_repo_with_release)
    assert not marker.exists()
    promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False, push=False, use_pr=False)
    # The gate must have ACTUALLY executed, not been silently skipped.
    assert marker.exists(), "integration.sh never ran — Gate 2 was silently skipped"
    from lib.gate_times import last_runs
    gate2 = [r for r in last_runs(50) if r["gate"] == "gate2"]
    assert len(gate2) == 1 and gate2[0]["result"] == "pass" and gate2[0]["feature"] == "release/1.1"
    assert gate2[0]["repo"] == tmp_repo_with_release.name


def test_promote_gate2_failure_aborts_before_push(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    # Break integration.sh IN THE _release WORKTREE — that is where Gate 2
    # resolves and executes the script from.
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    integ = rel_wt / "scripts" / "integration.sh"
    integ.write_text("#!/bin/sh\nexit 1\n")
    subprocess.run(["git", "commit", "-am", "broken integ"], cwd=rel_wt, check=True, capture_output=True)
    with pytest.raises(Gate2FailedError):
        promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False, push=False, use_pr=False)
    from lib.gate_times import last_runs
    assert [r["result"] for r in last_runs(50) if r["gate"] == "gate2"] == ["fail"]
    # Aborted BEFORE the merge to main.
    log = subprocess.run(["git", "log", "main", "--oneline"], cwd=tmp_repo_with_release,
                         capture_output=True, text=True).stdout
    assert "release 1.1" not in log.lower()


def test_promote_gate2_missing_script_raises_without_flag(tmp_repo_with_release: Path, fixed_owner: str):
    """A1: Gate 2 requested but integration.sh absent from the release branch must
    NOT silently pass — it must refuse unless --allow-missing-gate2 is given."""
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner, with_integration=False)
    with pytest.raises(Gate2FailedError, match="allow-missing-gate2"):
        promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False, push=False, use_pr=False)
    # Nothing merged to main.
    log = subprocess.run(["git", "log", "main", "--oneline"], cwd=tmp_repo_with_release,
                         capture_output=True, text=True).stdout
    assert "release 1.1" not in log.lower()


def test_promote_gate2_missing_script_proceeds_with_flag(tmp_repo_with_release: Path, fixed_owner: str, capsys):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner, with_integration=False)
    result = promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False, push=False,
                             use_pr=False, allow_missing_gate2=True)
    assert result["ok"] is True
    # Loud warning on stderr.
    err = capsys.readouterr().err
    assert "Gate 2 SKIPPED" in err
    assert "UNVERIFIED" in err


def test_promote_auto_cleanup_removes_feature_branch(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release, capture_output=True, text=True).stdout
    assert f"feat/{feat['id']}" not in branches
    assert "release/1.1" not in branches


def test_promote_auto_cleanup_archives_refined_backlog(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    archived = tmp_repo_with_release / ".claude" / "refined_backlog" / "_archive" / "1.1" / f"{feat['id']}-f"
    # Slug "f" because title was "F"
    # Note: the original folder should be moved, archive should exist
    archive_root = tmp_repo_with_release / ".claude" / "refined_backlog" / "_archive"
    assert archive_root.is_dir()


def test_promote_auto_cleanup_removes_feature_worktree(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    wt = tmp_repo_with_release / ".claude" / "worktrees"
    feature_wts = [d for d in wt.iterdir() if d.name.startswith(feat["id"])]
    assert feature_wts == []
    assert set(result["gc"]) >= {"removed", "skipped", "failed"}


def test_promote_clears_release_in_progress(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, use_pr=False)
    rj = json.loads((tmp_repo_with_release / ".release.json").read_text())
    assert rj["in_progress"] is False
    assert rj["last_promoted_version"] == "1.1"


def test_promote_keep_flag_skips_cleanup(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False)
    # Feature branch + release branch should still exist.
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release, capture_output=True, text=True).stdout
    assert f"feat/{feat['id']}" in branches
    assert "release/1.1" in branches


# ── PR mode: gh failure recovery + pre-existing PR (audit A3) ──────────────────

PR_URL = "https://github.com/o/r/pull/1"


class FakeGh:
    """Stub for the injected gh runner. Records the op sequence (create/view/
    checks/merge/edit) in `calls`, and the full argv of every invocation in
    `commands` (for tests that need to inspect an op's arguments, e.g. an
    `edit`'s --body); per-op results are (returncode, stdout, stderr) tuples."""

    def __init__(self, results: dict | None = None):
        self.calls: list[str] = []
        self.commands: list[list[str]] = []
        self.results = results or {}

    def __call__(self, cmd, **kwargs):
        assert cmd[0] == "gh" and cmd[1] == "pr"
        op = cmd[2]
        self.calls.append(op)
        self.commands.append(cmd)
        rc, out, err = self.results.get(op, (0, PR_URL, ""))
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)


def test_promote_pr_mode_gh_failure_leaves_release_in_progress(tmp_repo_with_release: Path, fixed_owner: str):
    """A3: a failed `gh pr create` (network/auth) must NOT finalize the release
    state — otherwise a retry hits NoReleaseInProgressError with no recovery."""
    from lib.backlog_paths import read_release_state
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"create": (1, "", "connect: network is unreachable"),
                 "view": (1, "", "no pull requests found")})
    with pytest.raises(Gate2FailedError, match="gh pr create failed"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, gh_runner=gh)
    # Release is still in progress → retry works.
    state = read_release_state(tmp_repo_with_release)
    assert state is not None and state["version"] == "1.1"
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             gh_runner=FakeGh())
    assert result["ok"] is True and result["pr_url"] == PR_URL
    assert read_release_state(tmp_repo_with_release) is None  # finalized after success


def test_promote_pr_mode_tolerates_existing_pr(tmp_repo_with_release: Path, fixed_owner: str):
    from lib.backlog_paths import read_release_state
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"create": (1, "", 'a pull request for branch "release/1.1" into branch "main" already exists'),
                 "view": (0, "https://github.com/o/r/pull/7", "")})
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, gh_runner=gh)
    assert result["ok"] is True
    assert result["pr_url"] == "https://github.com/o/r/pull/7"
    assert result["note"] == "PR already existed"
    # Treated as success → state finalized.
    assert read_release_state(tmp_repo_with_release) is None


def test_promote_pr_mode_finalized_state_reaches_origin_release_branch(tmp_repo_with_release: Path, fixed_owner: str):
    """Finalize now happens AFTER PR creation — the finalize commit must still be
    pushed so the squash-merge carries in_progress=False to main."""
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, gh_runner=FakeGh())
    origin = tmp_repo_with_release.parent / "origin.git"
    shown = subprocess.run(["git", "show", "release/1.1:.release.json"], cwd=origin,
                           capture_output=True, text=True)
    assert shown.returncode == 0
    rj = json.loads(shown.stdout)
    assert rj["in_progress"] is False
    assert rj["last_promoted_version"] == "1.1"


# ── --babysit: watch checks → squash-merge → cleanup (B4) ──────────────────────

def _record_cleanup(monkeypatch, gh: FakeGh, delegate: bool):
    """Monkeypatch promote's cleanup to record ordering in gh.calls."""
    import scripts.promote_release as pr_mod
    real_cleanup = pr_mod.cleanup

    def recording_cleanup(repo, version, **kwargs):
        gh.calls.append("cleanup")
        if delegate:
            return real_cleanup(repo, version=version, **kwargs)
        return {"ok": True, "version": version}

    monkeypatch.setattr(pr_mod, "cleanup", recording_cleanup)


def test_promote_babysit_runs_checks_merge_cleanup_in_order(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh()
    _record_cleanup(monkeypatch, gh, delegate=True)
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, gh_runner=gh)
    assert result["ok"] is True
    assert result["merged"] is True
    assert result["cleaned_up"] is True
    assert gh.calls == ["create", "checks", "merge", "cleanup"]
    # Real cleanup ran: release branch + worktrees pruned.
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert "release/1.1" not in branches
    assert not (tmp_repo_with_release / ".claude" / "worktrees" / "_release").exists()


def test_promote_babysit_failing_checks_stops_before_merge(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"checks": (1, "", "X some checks were not successful")})
    _record_cleanup(monkeypatch, gh, delegate=False)
    with pytest.raises(Gate2FailedError, match="NOT merging"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        babysit=True, gh_runner=gh)
    assert "merge" not in gh.calls
    assert "cleanup" not in gh.calls
    # Branches survive so the PR can still be fixed + merged manually.
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert "release/1.1" in branches


class _CheckRegistrationGh(FakeGh):
    """`gh pr checks --watch` exits 1 with 'no checks reported' until GitHub has
    registered the checks; `empty_polls` calls report that, later ones pass."""

    def __init__(self, empty_polls: int, results: dict | None = None):
        super().__init__(results)
        self.empty_polls = empty_polls

    def __call__(self, cmd, **kwargs):
        if cmd[2] == "checks" and self.empty_polls > 0:
            self.empty_polls -= 1
            self.calls.append("checks")
            self.commands.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="no checks reported on the 'release/1.1' branch\n")
        return super().__call__(cmd, **kwargs)


def test_promote_babysit_waits_for_checks_to_register_then_merges(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    """GitHub has not registered any check right after the PR opens, so
    `gh pr checks --watch` exits 1 with 'no checks reported'. That is not a CI
    failure: wait and watch again, then merge."""
    import scripts.promote_release as pr_mod
    monkeypatch.setattr(pr_mod.time, "sleep", lambda s: None)
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = _CheckRegistrationGh(empty_polls=2)
    _record_cleanup(monkeypatch, gh, delegate=False)
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, gh_runner=gh)
    assert result["ok"] is True and result["merged"] is True
    assert gh.calls == ["create", "checks", "checks", "checks", "merge", "cleanup"]


def test_promote_babysit_checks_that_never_register_stop_before_merge(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    """If no check ever appears (CI misconfigured), do not merge unverified."""
    import scripts.promote_release as pr_mod
    now = [0.0]
    monkeypatch.setattr(pr_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(pr_mod.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = _CheckRegistrationGh(empty_polls=10_000)
    with pytest.raises(Gate2FailedError, match="NOT merging"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        babysit=True, gh_runner=gh)
    assert "merge" not in gh.calls
    assert gh.calls.count("checks") > 1  # it did wait and retry
    assert now[0] >= pr_mod._CHECKS_REGISTER_TIMEOUT_S


def test_promote_babysit_real_check_failure_is_not_retried(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    import scripts.promote_release as pr_mod
    import types
    no_wait = types.SimpleNamespace(monotonic=pr_mod.time.monotonic,
                                    sleep=lambda s: pytest.fail("must not wait on a real failure"))
    monkeypatch.setattr(pr_mod, "time", no_wait)
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"checks": (1, "", "X some checks were not successful")})
    with pytest.raises(Gate2FailedError, match="NOT merging"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        babysit=True, gh_runner=gh)
    assert gh.calls.count("checks") == 1


def test_promote_babysit_red_checks_leave_release_in_progress_and_rerunnable(
        tmp_repo_with_release: Path, fixed_owner: str):
    """M1: babysit order is create PR → watch checks → finalize → merge → cleanup.
    Red checks must therefore leave in_progress=True so promote can simply be
    re-run after the fix — no bricked state."""
    from lib.backlog_paths import read_release_state
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"checks": (1, "", "X some checks were not successful")})
    with pytest.raises(Gate2FailedError, match="NOT merging"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        babysit=True, gh_runner=gh)
    assert "merge" not in gh.calls
    # Release still in progress — nothing finalized before green checks.
    state = read_release_state(tmp_repo_with_release)
    assert state is not None and state["version"] == "1.1"
    # And promote is re-runnable end-to-end once checks are green.
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, gh_runner=FakeGh())
    assert result["ok"] is True and result["merged"] is True
    assert read_release_state(tmp_repo_with_release) is None


def test_promote_babysit_merge_failure_skips_cleanup_and_names_recovery(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    """M1: checks green but `gh pr merge` fails → NO cleanup, state already
    finalized (finalize precedes merge), and the error names the recovery:
    merge manually, then promote --cleanup-only <v>."""
    from lib.backlog_paths import read_release_state
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"merge": (1, "", "GraphQL: base branch policy prohibits the merge")})
    _record_cleanup(monkeypatch, gh, delegate=False)
    with pytest.raises(Gate2FailedError) as ei:
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        babysit=True, gh_runner=gh)
    assert "cleanup" not in gh.calls
    assert gh.calls == ["create", "checks", "merge"]
    # Finalize happened AFTER green checks, BEFORE the merge attempt.
    assert read_release_state(tmp_repo_with_release) is None
    msg = str(ei.value)
    assert "Merge manually" in msg or "merge manually" in msg.lower()
    assert "--cleanup-only 1.1" in msg


def test_promote_after_finalize_names_cleanup_recovery(tmp_repo_with_release: Path, fixed_owner: str):
    """M1: re-running promote on a finalized-but-uncleaned release must not give
    the bare 'No release in progress' — it must point at --cleanup-only <v>."""
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                    gh_runner=FakeGh())  # PR mode, no babysit: finalized, uncleaned
    with pytest.raises(NoReleaseInProgressError, match="already finalized") as ei:
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                        gh_runner=FakeGh())
    assert "--cleanup-only 1.1" in str(ei.value)


def test_promote_fresh_repo_still_gets_bare_no_release_error(tmp_repo_with_release: Path):
    """No leftover worktree/branch at all → the plain error, no bogus hint."""
    with pytest.raises(NoReleaseInProgressError, match="No release in progress"):
        promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False)


def test_cli_gate2_defaults_on_deploy_defaults_off():
    """A1 (continued): README promises Gate 2 always runs at promote — the CLI
    must default --gate2 ON (opt out via --no-gate2). --deploy stays opt-in."""
    from scripts.promote_release import _build_parser
    p = _build_parser()
    args = p.parse_args([])
    assert args.gate2 is True
    assert args.deploy is False
    assert args.use_pr is True
    assert args.allow_missing_gate2 is False
    assert args.babysit is False
    assert p.parse_args(["--no-gate2"]).gate2 is False
    assert p.parse_args(["--gate2"]).gate2 is True
    assert p.parse_args(["--allow-missing-gate2"]).allow_missing_gate2 is True
    assert p.parse_args(["--babysit"]).babysit is True


def test_cleanup_subcommand_idempotent(tmp_repo_with_release: Path, fixed_owner: str):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False)
    # Now run cleanup manually (no PR exists for this local-only origin).
    gh = FakeGh({"view": (1, "", "no pull requests found")})
    cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)
    cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)  # second run should no-op


# ── B3: cleanup must not destroy an open, unmerged release PR ──────────────────


def _promoted_uncleaned(tmp_repo_with_release: Path, fixed_owner: str):
    """PR-mode promote WITHOUT babysit: finalized, PR open, cleanup not yet run."""
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False, gh_runner=FakeGh())
    return feat


def test_cleanup_refuses_while_release_pr_is_open(tmp_repo_with_release: Path, fixed_owner: str):
    """An OPEN PR means deleting the remote release branch would auto-close it,
    silently destroying an unmerged release. Cleanup must refuse."""
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"view": (0, "OPEN\n", "")})
    with pytest.raises((RuntimeError, Gate2FailedError), match="OPEN"):
        cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)
    # Nothing was deleted.
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert "release/1.1" in branches
    assert (tmp_repo_with_release / ".claude" / "worktrees" / "_release").exists()


def test_cleanup_proceeds_when_pr_merged(tmp_repo_with_release: Path, fixed_owner: str):
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"view": (0, "MERGED\n", "")})
    result = cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)
    assert result["ok"] is True
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert "release/1.1" not in branches


def test_cleanup_proceeds_when_no_pr_exists(tmp_repo_with_release: Path, fixed_owner: str):
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"view": (1, "", "no pull requests found for branch \"release/1.1\"")})
    result = cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)
    assert result["ok"] is True


def test_cleanup_refuses_when_gh_fails_for_other_reason(tmp_repo_with_release: Path, fixed_owner: str):
    """gh erroring for any other reason = unknown PR state = fail safe, with the
    --force-cleanup override named."""
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)
    gh = FakeGh({"view": (1, "", "could not determine base repo: no github remotes")})
    with pytest.raises((RuntimeError, Gate2FailedError), match="force-cleanup"):
        cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)


def test_cleanup_refuses_when_gh_binary_missing(tmp_repo_with_release: Path, fixed_owner: str):
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)

    def no_gh(cmd, **kwargs):
        raise FileNotFoundError("gh")

    with pytest.raises((RuntimeError, Gate2FailedError), match="force-cleanup"):
        cleanup(tmp_repo_with_release, version="1.1", gh_runner=no_gh)


def test_cleanup_force_overrides_pr_check(tmp_repo_with_release: Path, fixed_owner: str):
    _promoted_uncleaned(tmp_repo_with_release, fixed_owner)

    def must_not_be_called(cmd, **kwargs):
        raise AssertionError("gh must not run when --force-cleanup is given")

    result = cleanup(tmp_repo_with_release, version="1.1", gh_runner=must_not_be_called, force=True)
    assert result["ok"] is True
    branches = subprocess.run(["git", "branch"], cwd=tmp_repo_with_release,
                              capture_output=True, text=True).stdout
    assert "release/1.1" not in branches


def test_cli_has_force_cleanup_flag():
    from scripts.promote_release import _build_parser
    p = _build_parser()
    assert p.parse_args([]).force_cleanup is False
    assert p.parse_args(["--cleanup-only", "1.1", "--force-cleanup"]).force_cleanup is True


def test_cleanup_sweep_warns_and_continues_past_missing_catalog_entry(
    tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys
):
    """A6: the per-feature promote-stamp in the cleanup sweep must not kill the
    whole sweep when one entry drifted — warn (naming the id) and continue."""
    import scripts.promote_release as pr_mod
    from lib.catalog import CatalogEntryNotFoundError, mark_promoted_to_main as real_mark

    feat_a = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner, title="A")
    # Ship a second feature into the same release.
    idea_b = new_idea(tmp_repo_with_release, title="B")
    feat_b = promote_idea_to_refined(tmp_repo_with_release, idea_b["id"], allow_empty_spec=True)
    claim_b = claim_feature(tmp_repo_with_release, feat_b["id"], owner=fixed_owner)
    wt_b = Path(claim_b["worktree"])
    (wt_b / "b.txt").write_text("b")
    subprocess.run(["git", "add", "."], cwd=wt_b, check=True)
    subprocess.run(["git", "commit", "-m", "feat: b"], cwd=wt_b, check=True, capture_output=True)
    ship_current_work(wt_b)

    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                    push=False, keep=True, use_pr=False)

    def flaky_mark(cat, fid):
        if fid == feat_a["id"]:
            raise CatalogEntryNotFoundError(fid, cat)
        return real_mark(cat, fid)

    monkeypatch.setattr(pr_mod, "mark_promoted_to_main", flaky_mark)
    gh = FakeGh({"view": (1, "", "no pull requests found")})
    cleanup(tmp_repo_with_release, version="1.1", gh_runner=gh)

    err = capsys.readouterr().err
    assert feat_a["id"] in err  # one-line warning names the drifted id

    cat = json.loads(
        (tmp_repo_with_release / ".claude" / "refined_backlog" / "_catalog.json").read_text()
    )
    by_id = {e["id"]: e for e in cat}
    assert by_id[feat_b["id"]]["status"] == "promoted"  # sweep continued
    # feat_a's remaining cleanup steps still ran (folder archived).
    archive = tmp_repo_with_release / ".claude" / "refined_backlog" / "_archive" / "1.1"
    assert list(archive.glob(f"{feat_a['id']}-*"))


def test_deploy_runs_from_release_worktree_not_main_checkout(tmp_repo_with_release, monkeypatch):
    """--deploy must execute deploy-local.sh from the _release worktree.

    The local DB may already be migrated AHEAD of main by the release's own
    migrations (ship deploys release/<v>), so deploying main's tree fails
    alembic with "Can't locate revision".
    """
    from scripts.init_work_new_release import new_release
    from scripts import promote_release as pr

    new_release(tmp_repo_with_release)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"

    # A deploy script in BOTH trees, each recording the cwd it ran from.
    receipt = tmp_repo_with_release / "deploy-cwd.txt"
    for tree, tag in ((tmp_repo_with_release, "MAIN"), (rel_wt, "RELEASE")):
        scripts_dir = tree / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        sh = scripts_dir / "deploy-local.sh"
        sh.write_text(f'#!/bin/sh\necho {tag} "$PWD" >> "{receipt}"\n')
        sh.chmod(0o755)

    calls = []
    real_run = pr.subprocess.run

    def spy(cmd, *a, **kw):
        calls.append((cmd, kw.get("cwd")))
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(pr.subprocess, "run", spy)

    try:
        pr.promote_release(tmp_repo_with_release, run_deploy=True, run_gate2=False, use_pr=False,
                           allow_backlog_only=True)
    except Exception:
        pass  # we only assert on the deploy invocation, not the whole promote

    deploy_calls = [c for c in calls if "deploy-local.sh" in str(c[0])]
    assert deploy_calls, "deploy-local.sh was never invoked"
    # promote_release() does `repo = Path(repo).resolve()`; on macOS tmp_path sits
    # under /private/var while /var is a symlink, so compare RESOLVED paths.
    assert Path(deploy_calls[0][1]).resolve() == rel_wt.resolve(), (
        f"deploy ran from {deploy_calls[0][1]}, expected the _release worktree {rel_wt}"
    )
    assert "RELEASE" in receipt.read_text()
    assert "MAIN" not in receipt.read_text()


# ── Task 14: Gate 2 + deploy resolve their scripts through the hooks block ─────


def _poison_or_point_hooks(rel_wt: Path, hooks: dict, message: str) -> None:
    """Commit a `hooks` block on the release branch, in the _release worktree.

    Gate 2 and the deploy resolve from THIS tree (not the main checkout), so the
    hooks block that governs them is the release branch's own.
    """
    rj = rel_wt / ".release.json"
    state = json.loads(rj.read_text())
    state["hooks"] = hooks
    rj.write_text(json.dumps(state, indent=2) + "\n")
    subprocess.run(["git", "add", "-A"], cwd=rel_wt, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=rel_wt, check=True, capture_output=True)


def test_gate2_honours_a_custom_hooks_path(tmp_repo_with_release: Path, fixed_owner: str):
    """hooks.integration on the release branch is what Gate 2 executes."""
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner, with_integration=False)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    marker = tmp_repo_with_release.parent / "custom-gate2.marker"  # outside the repo: survives cleanup
    (rel_wt / "ci").mkdir(parents=True, exist_ok=True)
    sh = rel_wt / "ci" / "integ.sh"
    sh.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')
    sh.chmod(0o755)
    _poison_or_point_hooks(rel_wt, {"integration": "ci/integ.sh"}, "custom gate2 hook")

    promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False,
                    push=False, use_pr=False)
    assert marker.exists(), "the hooks.integration script never ran"


def test_gate2_bad_hooks_path_refuses_before_touching_main(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """An unusable hooks.integration must refuse the promote, not skip the gate."""
    from lib.hooks import HookPathError
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    _poison_or_point_hooks(rel_wt, {"integration": "../../evil.sh"}, "poison hooks.integration")

    with pytest.raises(HookPathError):
        promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False,
                        push=False, use_pr=False)
    log = subprocess.run(["git", "log", "main", "--oneline"], cwd=tmp_repo_with_release,
                         capture_output=True, text=True).stdout
    assert "release 1.1" not in log.lower()


def test_deploy_honours_a_custom_hooks_path(tmp_repo_with_release: Path, fixed_owner: str):
    """hooks.deploy_local on the release branch is what --deploy executes."""
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    receipt = tmp_repo_with_release.parent / "custom-deploy.txt"
    (rel_wt / "ci").mkdir(parents=True, exist_ok=True)
    sh = rel_wt / "ci" / "deploy.sh"
    sh.write_text(f'#!/bin/sh\necho "$PWD" >> "{receipt}"\nexit 0\n')
    sh.chmod(0o755)
    _poison_or_point_hooks(rel_wt, {"deploy_local": "ci/deploy.sh"}, "custom deploy hook")

    promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=True,
                    push=False, use_pr=False)
    assert receipt.exists(), "the hooks.deploy_local script never ran"
    assert Path(receipt.read_text().strip().splitlines()[0]).resolve() == rel_wt.resolve(), (
        "the custom deploy hook must still run from the _release worktree"
    )


def test_promote_syncs_main_and_includes_pr_body_disclosure(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """Proves that promote absorbs hotfix from origin/main before Gate 2 and adds PR line."""
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    repo = tmp_repo_with_release
    rel_wt = repo / ".claude" / "worktrees" / "_release"

    # Commit hotfix on main and push to origin
    (repo / "hotfix.txt").write_text("hotfix\n")
    subprocess.run(["git", "add", "hotfix.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "hotfix on main"], cwd=repo, check=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True)

    captured_pr = {}

    def fake_gh(args, **kwargs):
        cmd = list(args)
        if "create" in cmd:
            body_idx = cmd.index("--body") + 1
            captured_pr["body"] = cmd[body_idx]
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/org/repo/pull/1\n", stderr="")
        if "view" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/org/repo/pull/1\n", stderr="")
        return subprocess.run(args, **kwargs)

    res = promote_release(repo, run_gate2=False, run_deploy=False, use_pr=True,
                          babysit=False, gh_runner=fake_gh)
    assert res["ok"]
    assert (rel_wt / "hotfix.txt").exists()
    assert "- Synced with origin/main@" in captured_pr["body"]


def test_promote_babysit_race_aborts_if_main_advances_during_ci(
    tmp_repo_with_release: Path, fixed_owner: str
):
    """Proves that babysit aborts merge if origin/main advances while CI is watching."""
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    repo = tmp_repo_with_release

    def racing_gh(args, **kwargs):
        cmd = list(args)
        if "create" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/org/repo/pull/1\n", stderr="")
        if "checks" in cmd:
            # Main advances on origin while checks are running!
            (repo / "concurrent_hotfix.txt").write_text("racing hotfix\n")
            subprocess.run(["git", "add", "concurrent_hotfix.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "racing hotfix on main"], cwd=repo, check=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "merge" in cmd:
            raise AssertionError("merge should not have been called!")
        return subprocess.run(args, **kwargs)

    with pytest.raises(Gate2FailedError) as exc_info:
        promote_release(repo, run_gate2=False, run_deploy=False, use_pr=True,
                        babysit=True, gh_runner=racing_gh)
    assert "while PR checks were running" in str(exc_info.value)



# ── protected main: finalize via PR; babysit merge-race retry ──────────────────

def _protect_origin_main(repo: Path) -> None:
    """Make the bare origin reject pushes to main the way GitHub branch protection does."""
    origin = Path(subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo, check=True,
                                 capture_output=True, text=True).stdout.strip())
    hook = origin / "hooks" / "pre-receive"
    hook.write_text('#!/bin/sh\nwhile read old new ref; do\n'
                    '  if [ "$ref" = refs/heads/main ]; then\n'
                    '    echo "remote: error: GH006: Protected branch update failed for refs/heads/main." >&2\n'
                    '    exit 1\n  fi\ndone\n')
    hook.chmod(0o755)


def _rev(repo: Path, ref: str) -> str:
    return subprocess.run(["git", "rev-parse", ref], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def _cleanup_on_protected_main(repo: Path, gh: FakeGh) -> None:
    _scaffold_gates(repo, integration=False)
    new_release(repo, version="1.1")
    promote_release(repo, run_gate2=False, run_deploy=False, push=False, keep=True, use_pr=False,
                    allow_backlog_only=True)
    (repo / ".claude" / "refined_backlog" / "_catalog.json").write_text("[]\n")
    _protect_origin_main(repo)
    cleanup(repo, version="1.1", gh_runner=gh)


def test_cleanup_on_protected_main_finalizes_through_a_pr(tmp_repo_with_release: Path, fixed_owner: str):
    repo = tmp_repo_with_release
    gh = FakeGh({"view": (1, "", "no pull requests found")})
    _cleanup_on_protected_main(repo, gh)
    assert gh.calls[-3:] == ["create", "checks", "merge"]
    create = next(c for c in gh.commands if c[2] == "create")
    assert create[create.index("--head") + 1] == "chore/release-1.1-finalize"
    # The finalize commit travelled on the branch; local main was reset to origin/main.
    assert _rev(repo, "refs/remotes/origin/chore/release-1.1-finalize") != _rev(repo, "origin/main")
    assert _rev(repo, "main") == _rev(repo, "origin/main")


def test_cleanup_on_protected_main_admin_merges_when_checks_never_start(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    import scripts.promote_release as pr_mod
    now = [0.0]
    monkeypatch.setattr(pr_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(pr_mod.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    gh = FakeGh({"view": (1, "", "no pull requests found"),
                 "checks": (1, "", "no checks reported on the 'chore/release-1.1-finalize' branch")})
    _cleanup_on_protected_main(tmp_repo_with_release, gh)
    merge = next(c for c in gh.commands if c[2] == "merge")
    assert "--admin" in merge
    assert "--admin" in capsys.readouterr().err


def test_cleanup_on_protected_main_red_checks_do_not_merge(tmp_repo_with_release: Path, fixed_owner: str):
    gh = FakeGh({"view": (1, "", "no pull requests found"),
                 "checks": (1, "", "X some checks were not successful")})
    with pytest.raises(Gate2FailedError, match="NOT merging"):
        _cleanup_on_protected_main(tmp_repo_with_release, gh)
    assert "merge" not in gh.calls


class _BaseModifiedGh(FakeGh):
    """First `gh pr merge` fails with the GraphQL base-moved error; later ones succeed."""

    def __call__(self, cmd, **kwargs):
        if cmd[2] == "merge" and "merge" not in self.calls:
            self.calls.append("merge")
            self.commands.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="GraphQL: Base branch was modified. Review and try the merge again.")
        return super().__call__(cmd, **kwargs)


def test_promote_babysit_retries_merge_once_after_base_branch_modified(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    feat = _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = _BaseModifiedGh()
    _record_cleanup(monkeypatch, gh, delegate=False)
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, gh_runner=gh)
    assert result["merged"] is True
    assert gh.calls == ["create", "checks", "merge", "checks", "merge", "cleanup"]


def test_promote_babysit_keep_merges_without_cleanup(tmp_repo_with_release: Path, fixed_owner: str, monkeypatch):
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    gh = FakeGh()
    _record_cleanup(monkeypatch, gh, delegate=True)
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, keep=True, gh_runner=gh)
    assert result["merged"] is True
    assert result["cleaned_up"] is False
    assert "cleanup" not in gh.calls
    assert (tmp_repo_with_release / ".claude" / "worktrees" / "_release").exists()


def test_cleanup_backs_up_uncommitted_release_files(tmp_repo_with_release: Path, fixed_owner: str,
                                                    monkeypatch, tmp_path_factory):
    backup_root = tmp_path_factory.mktemp("wip")
    monkeypatch.setenv("PSRW_WIP_BACKUP_DIR", str(backup_root))
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    rel_wt = tmp_repo_with_release / ".claude" / "worktrees" / "_release"
    (rel_wt / ".claude" / "idea_backlog" / "I-999-wip").mkdir(parents=True)
    (rel_wt / ".claude" / "idea_backlog" / "I-999-wip" / "spec.md").write_text("someone's draft\n")
    (rel_wt / ".release.json").write_text((rel_wt / ".release.json").read_text() + "\n")
    gh = FakeGh()
    result = promote_release(tmp_repo_with_release, run_gate2=False, run_deploy=False,
                             babysit=True, gh_runner=gh)
    assert result["cleaned_up"] is True
    assert not rel_wt.exists()
    backups = list(backup_root.rglob("spec.md"))
    assert len(backups) == 1 and backups[0].read_text() == "someone's draft\n"
    assert backups[0].relative_to(backup_root).parts[0] == tmp_repo_with_release.name


def test_promote_gate2_slot_timeout_unfreezes_and_main_reports_it(
        tmp_repo_with_release: Path, fixed_owner: str, monkeypatch, capsys):
    import sys as _sys
    import scripts.promote_release as promote_mod
    from lib.release_freeze import frozen_since
    from tests._helpers import full_heavy_pool
    _setup_and_ship_feature(tmp_repo_with_release, fixed_owner)
    with full_heavy_pool(monkeypatch):
        with pytest.raises(TimeoutError, match="no heavy gate slot free"):
            promote_release(tmp_repo_with_release, run_gate2=True, run_deploy=False, push=False, use_pr=False)
        assert frozen_since(tmp_repo_with_release, "1.1") is None
        monkeypatch.chdir(tmp_repo_with_release)
        monkeypatch.setattr(_sys, "argv", ["promote_release.py", "--direct", "--no-push"])
        assert promote_mod.main() == 1
    assert "ERROR: TimeoutError: no heavy gate slot free" in capsys.readouterr().err
    assert frozen_since(tmp_repo_with_release, "1.1") is None
    assert not _gate2_marker(tmp_repo_with_release).exists()
    from lib.gate_times import last_runs
    assert [(r["feature"], r["result"], r["weight"]) for r in last_runs(50) if r["gate"] == "gate2"] == [
        ("release/1.1", "slot_timeout", "heavy")] * 2
