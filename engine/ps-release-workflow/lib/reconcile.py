"""Reconcile stale claims.json entries and duplicate F-NNN worktrees."""
from datetime import datetime, timezone
import fnmatch
import json
from pathlib import Path
import re
import sys

from lib.catalog import list_entries
from lib.git_ops import GitError, _run as git_run, is_ancestor
from lib.owner import self_ids
from lib.slug import SlugError, slugify
from lib.state import mutate_state, read_state
from lib.worktree_gc import (
    DEFAULT_ALLOWLIST,
    get_worktree_gitdir,
    has_running_process_in,
)

FEATURE_PREFIX_RE = re.compile(r"^(F-\d+)(?:-|$)")
_GIT_OP_INDICATORS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "BISECT_LOG", "AUTO_MERGE")


def _safe_catalog_entries(refined_cat: Path) -> list[dict]:
    if not refined_cat.is_file():
        return []
    try:
        entries = list_entries(refined_cat)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict) and "id" in e]


def _safe_read_claims(claims_file: Path) -> dict:
    try:
        data = read_state(claims_file, default={})
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_marker_strict(wt: Path, gitdir: Path | None) -> tuple[dict | None, str | None]:
    search_dirs = []
    if gitdir and gitdir.exists():
        search_dirs.append(gitdir)
    search_dirs.append(wt)
    for d in search_dirs:
        marker = d / "working-feature.json"
        if marker.is_file():
            try:
                data = json.loads(marker.read_text())
            except (json.JSONDecodeError, OSError):
                return None, "unreadable working-feature.json marker"
            if not isinstance(data, dict):
                return None, "invalid working-feature.json marker"
            return data, None
    return None, None


def _is_recent_claim(entry: dict, grace_seconds: float) -> bool:
    raw = entry.get("claimed_at")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        claimed_at = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if claimed_at.tzinfo is None:
        claimed_at = claimed_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - claimed_at).total_seconds() < grace_seconds


def _worktree_missing(repo: Path, wt_raw: object) -> bool:
    if not isinstance(wt_raw, str) or not wt_raw.strip():
        return False
    wt_path = Path(wt_raw)
    if not wt_path.is_absolute():
        wt_path = Path(repo) / wt_path
    return not wt_path.exists()


def reconcile_claims(
    repo: Path,
    refined_cat: Path,
    *,
    force_prune: set[str] | None = None,
    in_flight_grace_seconds: float = 60.0,
) -> list[str]:
    """Prune claims.json entries for shipped/promoted features or missing worktrees."""
    repo = Path(repo)
    claims_file = repo / ".claude" / "state" / "claims.json"
    if not claims_file.exists():
        return []

    forced = set(force_prune or ())
    pruned: list[str] = []

    def _prune(claims: dict) -> dict:
        pruned.clear()
        if not isinstance(claims, dict):
            return {}
        catalog = _safe_catalog_entries(refined_cat)
        status_by_id = {e["id"]: e.get("status") for e in catalog}

        for fid, entry in list(claims.items()):
            if fid in forced:
                claims.pop(fid, None)
                pruned.append(fid)
                continue
            if not isinstance(entry, dict):
                continue

            status = status_by_id.get(fid)
            wt_missing = _worktree_missing(repo, entry.get("worktree"))
            is_reopened = bool(entry.get("reopened"))

            if status == "promoted":
                claims.pop(fid, None)
                pruned.append(fid)
            elif status == "shipped":
                if not is_reopened:
                    claims.pop(fid, None)
                    pruned.append(fid)
                elif wt_missing and not _is_recent_claim(entry, in_flight_grace_seconds):
                    claims.pop(fid, None)
                    pruned.append(fid)
            elif wt_missing:
                if not (status == "open" and _is_recent_claim(entry, in_flight_grace_seconds)):
                    claims.pop(fid, None)
                    pruned.append(fid)
        return claims

    try:
        mutate_state(claims_file, _prune, default={})
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"⚠️  Could not reconcile {claims_file}: {exc}", file=sys.stderr)
        return []
    return sorted(pruned)


def _list_worktrees(repo: Path) -> tuple[dict[Path, bool], set[Path]]:
    repo_resolved = repo.resolve()
    registered: dict[Path, bool] = {}

    cp = git_run(repo, "worktree", "list", "--porcelain", check=False)
    if cp.returncode == 0 and cp.stdout.strip():
        for block in cp.stdout.strip().split("\n\n"):
            lines = [line.strip() for line in block.splitlines() if line.strip()]
            wt_path = None
            locked = False
            for line in lines:
                if line.startswith("worktree "):
                    raw = Path(line.split(" ", 1)[1].strip())
                    try:
                        wt_path = raw.resolve()
                    except OSError:
                        wt_path = raw
                elif line == "locked" or line.startswith("locked "):
                    locked = True
            if wt_path is None or wt_path == repo_resolved or wt_path.name == "_release":
                continue
            if not wt_path.is_dir():
                continue
            registered[wt_path] = locked

    candidates = set(registered.keys())
    wt_root = repo_resolved / ".claude" / "worktrees"
    if wt_root.is_dir():
        for child in wt_root.iterdir():
            if child.is_dir() and child.name != "_release":
                candidates.add(child.resolve())

    return registered, candidates


def _merge_target_refs(repo: Path) -> list[str]:
    refs: list[str] = []
    for candidate in ("refs/heads/main", "refs/remotes/origin/main"):
        if git_run(repo, "rev-parse", "--verify", "--quiet", candidate, check=False).returncode == 0:
            refs.append(candidate)
    cp = git_run(repo, "for-each-ref", "--format=%(refname)", "refs/heads/release/", check=False)
    if cp.returncode == 0:
        for line in cp.stdout.splitlines():
            ref = line.strip()
            if ref:
                refs.append(ref)
    return refs


def _check_duplicate_pruneable(
    repo: Path,
    dup: Path,
    feature_id: str,
    *,
    registered: dict[Path, bool],
    target_refs: list[str],
    claims: dict,
    catalog_status: str | None,
    my_ids: set[str],
) -> tuple[bool, str]:
    repo_resolved = repo.resolve()
    try:
        cwd = Path.cwd().resolve()
    except OSError:
        cwd = None

    if dup == repo_resolved or dup.name == "_release":
        return False, "protected worktree"
    if not dup.is_dir():
        return False, "worktree directory missing"
    if cwd is not None and (cwd == dup or dup in cwd.parents):
        return False, "current working directory is inside worktree"
    if dup not in registered:
        return False, "not a registered git worktree"
    if registered[dup]:
        return False, "worktree is locked"

    gitdir = get_worktree_gitdir(dup)
    if not gitdir or not gitdir.is_dir():
        return False, "missing linked worktree .git pointer"
    for op in _GIT_OP_INDICATORS:
        if (gitdir / op).exists():
            return False, f"git operation in progress ({op})"

    status_cp = git_run(dup, "status", "--porcelain", "--untracked-files=all", check=False)
    if status_cp.returncode != 0 or status_cp.stdout.strip():
        return False, "uncommitted changes"

    ignored_cp = git_run(dup, "status", "--porcelain", "--ignored=matching", check=False)
    if ignored_cp.returncode != 0:
        return False, "error checking ignored files"
    for line in ignored_cp.stdout.splitlines():
        if not line.startswith("!! "):
            continue
        rel_path = line[3:].strip()
        parts = Path(rel_path.rstrip("/")).parts
        allowlisted = any(
            part == pat or fnmatch.fnmatch(part, pat)
            for part in parts
            for pat in DEFAULT_ALLOWLIST
        ) or any(fnmatch.fnmatch(rel_path, pat) for pat in DEFAULT_ALLOWLIST)
        if not allowlisted:
            return False, f"non-allowlisted ignored file present: {rel_path}"

    head_cp = git_run(dup, "rev-parse", "HEAD", check=False)
    if head_cp.returncode != 0 or not head_cp.stdout.strip():
        return False, "cannot resolve worktree HEAD"
    head_sha = head_cp.stdout.strip()

    merged_ref = next((ref for ref in target_refs if is_ancestor(repo, head_sha, ref)), None)
    if merged_ref is None:
        return False, "unmerged commits not reachable from release/* or main"

    if has_running_process_in(dup):
        return False, "active process has cwd inside worktree"

    claim_entry = claims.get(feature_id)
    if isinstance(claim_entry, dict):
        claim_wt = claim_entry.get("worktree")
        if isinstance(claim_wt, str) and claim_wt.strip():
            try:
                claim_wt_path = Path(claim_wt)
                if not claim_wt_path.is_absolute():
                    claim_wt_path = repo_resolved / claim_wt_path
                claim_wt_resolved = claim_wt_path.resolve()
            except OSError:
                claim_wt_resolved = None
            if claim_wt_resolved == dup:
                c_sess = claim_entry.get("session_id")
                c_owner = claim_entry.get("owner")
                if c_sess and c_sess not in my_ids:
                    return False, f"owned by active session ({c_sess})"
                if not c_sess and c_owner and c_owner not in my_ids:
                    return False, f"owned by active session ({c_owner})"

    marker, marker_err = _read_marker_strict(dup, gitdir)
    if marker_err is not None:
        return False, marker_err
    if marker is not None and (
        catalog_status not in ("shipped", "promoted") or bool(marker.get("reopened"))
    ):
        m_sess = marker.get("session_id")
        m_owner = marker.get("owner")
        if m_sess and m_sess not in my_ids:
            return False, f"owned by active session ({m_sess})"
        if not m_sess and m_owner and m_owner not in my_ids:
            return False, f"owned by active session ({m_owner})"

    short_ref = merged_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    return True, short_ref


def _select_primary(
    repo: Path,
    feature_id: str,
    paths: set[Path],
    *,
    active_worktree: Path | None,
    planned_worktree: tuple[str, Path] | None,
    claims: dict,
    entry: dict | None,
    registered: dict[Path, bool],
    target_refs: list[str],
    my_ids: set[str],
) -> Path:
    if active_worktree is not None:
        active_resolved = active_worktree.resolve()
        if active_resolved in paths:
            return active_resolved

    claim_entry = claims.get(feature_id)
    if isinstance(claim_entry, dict) and isinstance(claim_entry.get("worktree"), str):
        try:
            claim_wt_path = Path(claim_entry["worktree"])
            if not claim_wt_path.is_absolute():
                claim_wt_path = repo.resolve() / claim_wt_path
            claim_wt = claim_wt_path.resolve()
            if claim_wt in paths and claim_wt.is_dir():
                return claim_wt
        except OSError:
            pass

    if planned_worktree and planned_worktree[0] == feature_id:
        planned_resolved = planned_worktree[1].resolve()
        if planned_resolved in paths:
            return planned_resolved

    if isinstance(entry, dict) and entry.get("title"):
        try:
            canonical = (repo.resolve() / ".claude" / "worktrees" / f"{feature_id}-{slugify(entry['title'])}").resolve()
        except SlugError:
            canonical = None
        if canonical is not None and canonical in paths:
            return canonical

    catalog_status = entry.get("status") if isinstance(entry, dict) else None

    def _rank(p: Path) -> tuple[int, float, str]:
        pruneable, _ = _check_duplicate_pruneable(
            repo,
            p,
            feature_id,
            registered=registered,
            target_refs=target_refs,
            claims=claims,
            catalog_status=catalog_status,
            my_ids=my_ids,
        )
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (0 if pruneable else 1, mtime, str(p))

    return max(paths, key=_rank)


def reconcile_duplicate_worktrees(
    repo: Path,
    refined_cat: Path,
    *,
    active_worktree: Path | None = None,
    planned_worktree: tuple[str, Path] | None = None,
    current_owner: str | None = None,
) -> dict:
    """Detect duplicate worktrees sharing an F-NNN prefix; safely auto-prune or warn."""
    repo = Path(repo).resolve()
    registered, candidates = _list_worktrees(repo)

    groups: dict[str, set[Path]] = {}
    for wt in candidates:
        m = FEATURE_PREFIX_RE.match(wt.name)
        if m:
            groups.setdefault(m.group(1), set()).add(wt)

    if planned_worktree is not None:
        planned_fid, planned_path = planned_worktree
        groups.setdefault(planned_fid, set()).add(planned_path.resolve())

    duplicate_groups = {fid: paths for fid, paths in groups.items() if len(paths) >= 2}
    if not duplicate_groups:
        return {"pruned_worktrees": [], "warnings": []}

    claims = _safe_read_claims(repo / ".claude" / "state" / "claims.json")
    catalog = _safe_catalog_entries(refined_cat)
    entry_by_id = {e["id"]: e for e in catalog}
    target_refs = _merge_target_refs(repo)
    my_ids = self_ids(generate=False)
    if current_owner:
        my_ids.add(current_owner)

    pruned_worktrees: list[str] = []
    warnings: list[str] = []

    for fid in sorted(duplicate_groups):
        paths = duplicate_groups[fid]
        entry = entry_by_id.get(fid)
        catalog_status = entry.get("status") if isinstance(entry, dict) else None
        primary = _select_primary(
            repo,
            fid,
            paths,
            active_worktree=active_worktree,
            planned_worktree=planned_worktree,
            claims=claims,
            entry=entry,
            registered=registered,
            target_refs=target_refs,
            my_ids=my_ids,
        )

        for dup in sorted(p for p in paths if p != primary):
            if not dup.is_dir():
                continue
            can_prune, detail = _check_duplicate_pruneable(
                repo,
                dup,
                fid,
                registered=registered,
                target_refs=target_refs,
                claims=claims,
                catalog_status=catalog_status,
                my_ids=my_ids,
            )
            if can_prune:
                try:
                    git_run(repo, "worktree", "remove", str(dup))
                    pruned_worktrees.append(str(dup))
                    print(
                        f"🧹 Pruned clean duplicate worktree {dup.name} for {fid} (merged into {detail})",
                        file=sys.stderr,
                    )
                except GitError as exc:
                    warn = f"⚠️  Duplicate worktree for {fid} kept: {dup.name} (remove failed: {exc})"
                    warnings.append(warn)
                    print(warn, file=sys.stderr)
            else:
                warn = f"⚠️  Duplicate worktree for {fid} kept: {dup.name} ({detail})"
                warnings.append(warn)
                print(warn, file=sys.stderr)

    if pruned_worktrees:
        git_run(repo, "worktree", "prune", check=False)

    return {"pruned_worktrees": pruned_worktrees, "warnings": warnings}
