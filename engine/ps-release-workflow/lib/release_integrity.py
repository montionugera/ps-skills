"""Release integrity guards: refuse ships and promotes that would silently lose
code or land an empty / bookkeeping-only release on main.

Ported from RSI-2026-W50-audy-01 (release_integrity_guard.py, sha256 80da24e6dc55)
with the blind-audit hardenings. Read-only git inspection: never mutates a tree or ref.
"""
from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lib.git_ops import _run as git_run
from lib.main_sync import _BOOKKEEPING_DIRS, _BOOKKEEPING_FILE


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    reason_code: str | None = None
    message: str = ""
    changed_files: tuple[str, ...] = ()
    substantive_files: tuple[str, ...] = ()
    bookkeeping_files: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return git_run(cwd, "-c", "core.quotepath=false", *args, check=False)
    except UnicodeDecodeError as e:
        return subprocess.CompletedProcess(args, 1, "", f"undecodable git output: {e}")


def is_bookkeeping_path(path: str) -> bool:
    """True only for psrw bookkeeping (.release.json and the backlog/state dirs).
    Real config under .claude/ (team-org.json, skills/) is substantive."""
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm == _BOOKKEEPING_FILE or norm.startswith(_BOOKKEEPING_DIRS)


def _diff_name_only_z(cwd: Path, base_ref: str, head_ref: str) -> tuple[bool, list[str], str]:
    cp = _git(cwd, "diff", "-z", "--name-only", f"{base_ref}...{head_ref}")
    if cp.returncode != 0:
        return False, [], (cp.stderr or cp.stdout or "").strip()
    return True, [p for p in cp.stdout.split("\0") if p], ""


def _merge_changes(cwd: Path, base: str, tip: str) -> tuple[bool, list[str], str]:
    """Paths merging tip into base would actually change. A three-dot diff picks one
    merge base and, on a criss-cross (feature merged main, release then synced it), reports
    files base already has. A conflicting merge falls back to the three-dot diff: ship's
    conflict precheck and the real merge refuse those anyway."""
    mt = _git(cwd, "merge-tree", "--write-tree", "--no-messages", base, tip)
    if mt.returncode == 1:
        return _diff_name_only_z(cwd, base, tip)
    if mt.returncode != 0 or not mt.stdout.split():
        return False, [], (mt.stderr or mt.stdout or "").strip()
    cp = _git(cwd, "diff", "-z", "--name-only", base, mt.stdout.split()[0])
    if cp.returncode != 0:
        return False, [], (cp.stderr or cp.stdout or "").strip()
    return True, [p for p in cp.stdout.split("\0") if p], ""


def _partition_paths(paths: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return (tuple(p for p in paths if not is_bookkeeping_path(p)),
            tuple(p for p in paths if is_bookkeeping_path(p)))


def _rev_parse(cwd: Path, ref: str) -> str | None:
    cp = _git(cwd, "rev-parse", "--verify", "--quiet", ref)
    return (cp.stdout.strip() or None) if cp.returncode == 0 else None


def _is_ancestor(cwd: Path, maybe_ancestor: str, descendant: str) -> bool | None:
    rc = _git(cwd, "merge-base", "--is-ancestor", maybe_ancestor, descendant).returncode
    return {0: True, 1: False}.get(rc)


def _merged_by_ship(cwd: Path, tip: str, head: str, branch: str) -> bool:
    """tip is a second parent of ship's own `merge <branch> into ...` commit on head's
    first-parent line (a merge by another feature or a sync does not count)."""
    cp = _git(cwd, "log", "--first-parent", "--merges", "--ancestry-path",
              "--format=%P%x09%s", f"{tip}..{head}")
    for line in cp.stdout.splitlines() if cp.returncode == 0 else ():
        parents, _, subject = line.partition("\t")
        if tip in parents.split()[1:] and subject.startswith(f"merge {branch} into "):
            return True
    return False


def check_feature_worktree_for_ship(
    worktree: Path,
    rel_wt: Path,
    feature_id: str,
    release_branch: str,
    *,
    prior_status: str | None = None,
    prior_shipped_sha: str | None = None,
    allow_backlog_only: bool = False,
) -> GuardResult:
    """Before Gate 1: the worktree is attached to feat/<F-NNN> at its tip, and that
    tip carries a non-empty, non-bookkeeping-only diff against release/<v>."""
    worktree = Path(worktree).resolve()
    rel_wt = Path(rel_wt).resolve()
    expected_branch = f"feat/{feature_id}"

    sym = _git(worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
    wt_head_sha = _rev_parse(worktree, "HEAD")
    branch_tip_sha = _rev_parse(rel_wt, f"refs/heads/{expected_branch}")

    if sym.returncode != 0 or not sym.stdout.strip():
        extra = ""
        fix = f"checkout -B {expected_branch} HEAD"
        if wt_head_sha and branch_tip_sha and wt_head_sha != branch_tip_sha:
            ahead_cp = _git(worktree, "rev-list", "--left-right", "--count",
                            f"{branch_tip_sha}...{wt_head_sha}")
            behind_n, ahead_n = (ahead_cp.stdout.split() + ["?", "?"])[:2] \
                if ahead_cp.returncode == 0 else ("?", "?")
            extra = (f" Worktree HEAD ({wt_head_sha[:8]}) diverges from {expected_branch} "
                     f"({branch_tip_sha[:8]}: HEAD has {ahead_n} commit(s) the branch lacks, "
                     f"the branch has {behind_n} HEAD lacks).")
            if ahead_n == "0":
                fix = f"checkout {expected_branch}"  # HEAD is behind: never reset the branch back
            elif behind_n != "0":
                fix = None  # truly diverged: no one-line fix is safe
        hint = (f" Attach it first: git -C {shlex.quote(str(worktree))} {fix}" if fix else
                f" Reconcile HEAD and {expected_branch} by hand (merge or rebase), then attach.")
        return GuardResult(
            ok=False, reason_code="detached_feature_head",
            message=(f"Refusing to ship {feature_id}: feature worktree {worktree.name} has a "
                     f"detached HEAD.{extra}{hint}"),
            details={"worktree_head": wt_head_sha, "branch_tip": branch_tip_sha,
                     "expected_branch": expected_branch},
        )

    actual_branch = sym.stdout.strip()
    if actual_branch != expected_branch:
        return GuardResult(
            ok=False, reason_code="wrong_feature_branch",
            message=(f"Refusing to ship {feature_id}: worktree {worktree.name} is checked out on "
                     f"'{actual_branch}', expected '{expected_branch}'. Gate 1 would test "
                     f"'{actual_branch}' while merge targets '{expected_branch}'."),
            details={"actual_branch": actual_branch, "expected_branch": expected_branch,
                     "worktree_head": wt_head_sha, "branch_tip": branch_tip_sha},
        )

    if branch_tip_sha is None:
        return GuardResult(
            ok=False, reason_code="missing_feature_branch",
            message=f"Refusing to ship {feature_id}: branch {expected_branch} does not exist.",
            details={"expected_branch": expected_branch},
        )

    if wt_head_sha != branch_tip_sha:
        return GuardResult(
            ok=False, reason_code="branch_head_mismatch",
            message=(f"Refusing to ship {feature_id}: worktree HEAD ({(wt_head_sha or 'none')[:8]}) "
                     f"does not match {expected_branch} ({branch_tip_sha[:8]})."),
            details={"worktree_head": wt_head_sha, "branch_tip": branch_tip_sha},
        )

    # An explicit release ref that does not resolve fails closed; HEAD is only a
    # fallback when the caller named no release branch at all.
    rel_head_sha = _rev_parse(rel_wt, release_branch) if release_branch else _rev_parse(rel_wt, "HEAD")
    if rel_head_sha is None:
        return GuardResult(
            ok=False, reason_code="missing_release_branch",
            message=f"Refusing to ship {feature_id}: release ref '{release_branch or 'HEAD'}' could not be resolved.",
        )

    # Idempotent re-ship: this exact tip is already catalogued shipped and merged.
    merged = _is_ancestor(rel_wt, branch_tip_sha, rel_head_sha) is True
    if (prior_status == "shipped" and merged
            and (not prior_shipped_sha
                 or _rev_parse(rel_wt, f"{prior_shipped_sha}^{{commit}}") == branch_tip_sha)):
        return GuardResult(ok=True, details={"reship": True, "branch_tip": branch_tip_sha})
    # Crash recovery: ship's own merge of this branch landed but its catalog write did
    # not. A tip absorbed by another feature's merge or a sync stays refused.
    if merged and _merged_by_ship(rel_wt, branch_tip_sha, rel_head_sha, expected_branch):
        return GuardResult(ok=True, details={"reship": True, "recovered": True,
                                             "branch_tip": branch_tip_sha})

    ahead_cp = _git(rel_wt, "rev-list", "--count", f"{rel_head_sha}..{branch_tip_sha}")
    try:
        commits_ahead = int(ahead_cp.stdout.strip()) if ahead_cp.returncode == 0 else None
    except ValueError:
        commits_ahead = None
    if commits_ahead is None:
        return GuardResult(
            ok=False, reason_code="rev_list_error",
            message=(f"Refusing to ship {feature_id}: could not count commits of {expected_branch} "
                     f"ahead of {release_branch} ({(ahead_cp.stderr or ahead_cp.stdout).strip()})."),
        )
    if commits_ahead < 1:
        return GuardResult(
            ok=False, reason_code="empty_feature_ship",
            message=(f"Refusing to ship {feature_id}: {expected_branch} ({branch_tip_sha[:8]}) has 0 "
                     f"commits ahead of {release_branch} ({rel_head_sha[:8]}). Commit your changes "
                     f"on {expected_branch} first."),
            details={"commits_ahead": commits_ahead, "branch_tip": branch_tip_sha,
                     "release_head": rel_head_sha},
        )

    diff_ok, changed, diff_err = _merge_changes(rel_wt, rel_head_sha, branch_tip_sha)
    if not diff_ok:
        return GuardResult(ok=False, reason_code="diff_error",
                           message=f"Refusing to ship {feature_id}: git diff failed ({diff_err}).")
    if not changed:
        return GuardResult(
            ok=False, reason_code="empty_feature_ship",
            message=(f"Refusing to ship {feature_id}: {expected_branch} has {commits_ahead} commit(s) "
                     f"ahead of {release_branch} but 0 net changed files (empty or self-reverted commit)."),
            details={"commits_ahead": commits_ahead, "branch_tip": branch_tip_sha},
        )

    substantive, bookkeeping = _partition_paths(changed)
    files = {"changed_files": tuple(changed), "substantive_files": substantive,
             "bookkeeping_files": bookkeeping}
    if not substantive and not allow_backlog_only:
        return GuardResult(
            ok=False, reason_code="backlog_only_feature_ship",
            message=(f"Refusing to ship {feature_id}: diff vs {release_branch} touches only psrw "
                     f"bookkeeping files ({', '.join(bookkeeping[:5])}) with 0 code/config/docs "
                     f"changes. Pass --allow-backlog-only if this bookkeeping-only ship is intentional."),
            details={"commits_ahead": commits_ahead}, **files,
        )
    return GuardResult(ok=True, details={"commits_ahead": commits_ahead, "branch_tip": branch_tip_sha},
                       **files)


def check_release_for_promote(
    rel_wt: Path,
    main_ref: str,
    release_branch: str,
    *,
    catalog_entries: list[dict[str, Any]] | None = None,
    release_version: str | None = None,
    archived_ids: set[str] | None = None,
    allow_backlog_only: bool = False,
) -> GuardResult:
    """Before Gate 2: release/<v> carries substantive changes vs main, and every
    feature shipped on it has a shipped_sha merged into release/<v> but not on main."""
    rel_wt = Path(rel_wt).resolve()
    main_sha = _rev_parse(rel_wt, main_ref)
    rel_sha = _rev_parse(rel_wt, release_branch)
    if not main_sha or not rel_sha:
        return GuardResult(
            ok=False, reason_code="missing_ref",
            message=f"Refusing to promote: could not resolve main_ref='{main_ref}' or release='{release_branch}'.",
        )

    diff_ok, changed, diff_err = _diff_name_only_z(rel_wt, main_sha, rel_sha)
    if not diff_ok:
        return GuardResult(
            ok=False, reason_code="diff_error",
            message=f"Refusing to promote {release_branch}: git diff vs {main_ref} failed ({diff_err}).",
        )
    if not changed:
        return GuardResult(
            ok=False, reason_code="empty_release_promote",
            message=(f"Refusing to promote {release_branch}: 0 changed files relative to {main_ref} "
                     f"({main_sha[:8]}...{rel_sha[:8]})."),
            details={"main_sha": main_sha, "release_sha": rel_sha},
        )

    substantive, bookkeeping = _partition_paths(changed)
    files = {"changed_files": tuple(changed), "substantive_files": substantive,
             "bookkeeping_files": bookkeeping}
    if not substantive and not allow_backlog_only:
        return GuardResult(
            ok=False, reason_code="backlog_only_release_promote",
            message=(f"Refusing to promote {release_branch}: all {len(bookkeeping)} changed file(s) vs "
                     f"{main_ref} are psrw bookkeeping ({', '.join(bookkeeping[:5])}) with 0 "
                     "code/config/docs changes. Pass --allow-backlog-only only if a "
                     "bookkeeping-only promote is intentional."),
            details={"main_sha": main_sha, "release_sha": rel_sha}, **files,
        )

    if catalog_entries and not allow_backlog_only:
        archived = archived_ids or set()
        missing: list[str] = []
        invalid: list[str] = []
        unmerged: list[str] = []
        on_main: list[str] = []
        git_errors: list[str] = []
        for entry in catalog_entries:
            if not isinstance(entry, dict):
                continue
            fid = str(entry.get("id") or "")
            if not fid or fid in archived or entry.get("status") != "shipped":
                continue
            entry_rel = entry.get("release_version") or entry.get("release")
            if release_version and entry_rel not in (None, release_version):
                continue
            shipped_sha = entry.get("shipped_sha")
            if not shipped_sha:
                # Legacy rows (no release recorded) predate shipped_sha; an
                # active-release row without one cannot be proven to have landed.
                if entry_rel is not None:
                    missing.append(fid)
                continue
            resolved = _rev_parse(rel_wt, f"{shipped_sha}^{{commit}}")
            if not resolved:
                invalid.append(f"{fid}@{str(shipped_sha)[:8]}")
                continue
            tag = f"{fid}@{resolved[:8]}"
            in_release = _is_ancestor(rel_wt, resolved, rel_sha)
            in_main = _is_ancestor(rel_wt, resolved, main_sha) if in_release else False
            if in_release is None or in_main is None:
                git_errors.append(tag)
            elif not in_release:
                unmerged.append(tag)
            elif in_main:
                on_main.append(tag)
        if git_errors:
            return GuardResult(
                ok=False, reason_code="git_error",
                message=(f"Refusing to promote {release_branch}: git merge-base failed checking "
                         f"shipped_sha ancestry for {', '.join(git_errors)}."),
                details={"git_errors": git_errors}, **files,
            )
        if missing:
            return GuardResult(
                ok=False, reason_code="missing_shipped_sha",
                message=(f"Refusing to promote {release_branch}: shipped feature(s) on {release_version} "
                         f"have no shipped_sha in the catalog: {', '.join(missing)}. Re-ship them."),
                details={"missing_shipped_sha": missing}, **files,
            )
        if invalid:
            return GuardResult(
                ok=False, reason_code="invalid_shipped_sha",
                message=(f"Refusing to promote {release_branch}: catalog shipped_sha not found in git: "
                         f"{', '.join(invalid)}."),
                details={"invalid_shas": invalid}, **files,
            )
        if unmerged:
            return GuardResult(
                ok=False, reason_code="unmerged_shipped_sha",
                message=(f"Refusing to promote {release_branch}: shipped_sha is not merged into "
                         f"{release_branch} (orphaned or on another branch): {', '.join(unmerged)}. "
                         "Re-ship the feature."),
                details={"unmerged_shas": unmerged}, **files,
            )
        if on_main:
            return GuardResult(
                ok=False, reason_code="empty_shipped_feature_on_release",
                message=(f"Refusing to promote {release_branch}: shipped feature(s) have shipped_sha "
                         f"already on {main_ref} (0 commits ahead — likely detached-HEAD/empty ship): "
                         f"{', '.join(on_main)}. Re-ship the missing commits or pass "
                         "--allow-backlog-only if already landed on main."),
                details={"empty_features": on_main}, **files,
            )

    return GuardResult(ok=True, details={"main_sha": main_sha, "release_sha": rel_sha}, **files)
