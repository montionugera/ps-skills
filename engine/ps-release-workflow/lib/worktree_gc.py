"""worktree_gc — Shared safety core for worktree garbage collection and teardown.

Implements safety checks S1–S8 and liveness checks L1–L3 per Thinker architectural ruling.
"""
import fnmatch
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from lib.catalog import find_entry, list_entries
from lib.git_ops import _run as git_run, GitError

DEFAULT_ALLOWLIST = {
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "bin",
    ".build",
    ".next",
    ".svelte-kit",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    ".turbo",
    ".DS_Store",
    ".dart_tool",
    ".gradle",
    ".godot",
    ".mono",
    "graft",
    ".adal",
    ".agents",
    ".obsidian",
    ".ultracode_logs",
    ".superpowers",
    ".cursor",
    ".gemini",
    ".codex",
    ".kiro",
    ".windsurf",
    "playwright-report",
    "test-results",
    "AGENTS.md",
    "GEMINI.md",
    "opencode.json",
    ".mcp.json",
    "copilot-instructions.md",
    "cover.out",
    "*.html",
    "*.tsbuildinfo",
    ".idea",
    ".vscode",
    "target-agy",
    "builds",
    "studio-cache",
    ".claude/state",
}

L1_REASON = "L1: an active process has its current working directory inside worktree"
L2_REASON = "L2: an active container mounts this worktree"


def _contained_non_symlink_path(wt: Path, rel_path: str) -> Optional[Path]:
    """Resolve `wt / rel_path` only if every component from `wt` down is not a symlink
    and stays inside `wt`. Fails closed (returns None) on traversal, symlink, or OSError."""
    norm_rel = rel_path.rstrip("/")
    if not norm_rel or norm_rel.startswith("/"):
        return None
    parts = Path(norm_rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    try:
        wt_resolved = wt.resolve()
        cur = wt
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                return None
            if not cur.resolve().is_relative_to(wt_resolved):
                return None
        return cur
    except OSError:
        return None


def _tree_has_symlink(path: Path) -> bool:
    """Fail closed (return True) if `path` or any descendant is a symlink or unreadable."""
    try:
        if path.is_symlink():
            return True
        if not path.is_dir():
            return False
        with os.scandir(path) as it:
            for entry in it:
                if entry.is_symlink():
                    return True
                if entry.is_dir(follow_symlinks=False) and _tree_has_symlink(Path(entry.path)):
                    return True
        return False
    except OSError:
        return True


def _is_empty_dir_tree(path: Path, wt_resolved: Path) -> bool:
    """Return True only if `path` is a real non-symlink dir inside `wt_resolved`
    containing zero files, zero symlinks, and zero special entries recursively."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        if not path.resolve().is_relative_to(wt_resolved):
            return False
        with os.scandir(path) as it:
            for entry in it:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    return False
                if not _is_empty_dir_tree(Path(entry.path), wt_resolved):
                    return False
        return True
    except OSError:
        return False


def list_ignored_entries(wt: Path) -> list[str]:
    """Return repo-relative paths reported as ignored (`!! `) via `git status --porcelain -z`."""
    cp = git_run(wt, "status", "--porcelain", "-z", "--ignored=matching", check=False)
    if cp.returncode != 0:
        raise GitError(cp.stderr.strip() or f"git status exited {cp.returncode}")
    records = cp.stdout.split("\0")
    ignored: list[str] = []
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        if not rec:
            continue
        status = rec[:2]
        if rec.startswith("!! "):
            ignored.append(rec[3:])
        elif "R" in status or "C" in status:
            i += 1
    return ignored


def is_ignored_entry_allowlisted(
    wt: Path, rel_path: str, allowlist: set[str] | frozenset[str] = DEFAULT_ALLOWLIST
) -> bool:
    """Return True if git-ignored `rel_path` in `wt` is safe to discard (S5)."""
    norm_rel = rel_path.rstrip("/")
    if not norm_rel or norm_rel.startswith("/"):
        return False
    parts = Path(norm_rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return False

    for pattern in allowlist:
        if "/" in pattern:
            norm_pat = pattern.strip("/")
            if not norm_pat:
                continue
            if norm_rel == norm_pat or norm_rel.startswith(norm_pat + "/"):
                target = _contained_non_symlink_path(wt, norm_rel)
                if target is not None and not _tree_has_symlink(target):
                    return True
        else:
            if any(part == pattern or fnmatch.fnmatch(part, pattern) for part in parts):
                return True
            if fnmatch.fnmatch(norm_rel, pattern):
                return True

    if rel_path.endswith("/"):
        target = _contained_non_symlink_path(wt, norm_rel)
        if target is not None:
            try:
                if _is_empty_dir_tree(target, wt.resolve()):
                    return True
            except OSError:
                return False
    return False


def gc_lock_key(repo: Path, wt: Path) -> Path:
    """Per-worktree lock key shared by `psrw gc --apply` and ship's teardown."""
    return Path(repo).resolve() / ".claude" / "state" / f"gc-{Path(wt).name}.lock"


def get_worktree_gitdir(wt: Path) -> Optional[Path]:
    """Resolve the gitdir for a linked worktree from its .git file."""
    git_file = wt / ".git"
    if not git_file.is_file():
        return None
    try:
        content = git_file.read_text().strip()
        if content.startswith("gitdir:"):
            target = content.split("gitdir:", 1)[1].strip()
            p = Path(target)
            if not p.is_absolute():
                p = (wt / p).resolve()
            return p
    except OSError:
        pass
    return None


def get_working_feature_marker(wt: Path, gitdir: Optional[Path] = None) -> Optional[dict]:
    """Find and parse working-feature.json in gitdir or wt root."""
    search_dirs = []
    if gitdir and gitdir.exists():
        search_dirs.append(gitdir)
    search_dirs.append(wt)

    for d in search_dirs:
        marker = d / "working-feature.json"
        if marker.is_file():
            try:
                return json.loads(marker.read_text())
            except (json.JSONDecodeError, OSError):
                pass
    return None


def is_worktree_locked(repo: Path, wt: Path) -> bool:
    """Check if git worktree list --porcelain marks this worktree as locked."""
    try:
        cp = git_run(repo, "worktree", "list", "--porcelain", check=False)
        if cp.returncode != 0:
            raise RuntimeError(f"git worktree list exited {cp.returncode}")
        blocks = cp.stdout.strip().split("\n\n")
        wt_resolved = str(wt.resolve())
        for block in blocks:
            lines = [line.strip() for line in block.split("\n")]
            is_target = any(line.startswith("worktree ") and Path(line.split(" ", 1)[1]).resolve() == wt.resolve() for line in lines)
            if is_target:
                return any(line == "locked" or line.startswith("locked ") for line in lines)
    except Exception as e:
        print(f"psrw: lock check failed ({e}); treating {wt} as locked", file=sys.stderr)
        return True
    return False


def has_running_process_in(wt: Path, *, exclude_ancestors: bool = False) -> bool:
    """L1: True if a process other than this one or its parent has cwd under wt.

    exclude_ancestors also skips the whole ancestor chain: only for tearing down
    the caller's own worktree (shell -> psrw -> ship run from inside it), never
    for other worktrees, where an ancestor sitting there is a live session.
    lsof runs from / so it never reports itself. Fails closed: if lsof cannot
    run, errors, or lists no processes at all, the worktree is treated as in use.
    """
    try:
        cp = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-R", "-FpRn"],
            cwd="/",  # else lsof, our child, would report its own inherited cwd
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"psrw: lsof failed ({e}); treating {wt} as in use", file=sys.stderr)
        return True

    parents: dict[int, int] = {}
    cwds: list[tuple[int, str]] = []
    pid = None
    for line in cp.stdout.splitlines():
        tag, val = line[:1], line[1:]
        try:
            if tag == "p":
                pid = int(val)
            elif tag == "R" and pid is not None:
                parents[pid] = int(val)
            elif tag == "n" and pid is not None:
                cwds.append((pid, val))
        except ValueError:
            cwds = []
            break
    if cp.returncode != 0 or not cwds:
        print(f"psrw: lsof exited {cp.returncode} with no usable output; treating {wt} as in use",
              file=sys.stderr)
        return True

    excluded = {os.getpid(), os.getppid()}
    if exclude_ancestors:
        cur = parents.get(os.getppid(), 0)
        while cur > 1 and cur not in excluded:
            excluded.add(cur)
            cur = parents.get(cur, 0)

    wt_str = str(Path(wt).resolve())
    return any(
        p not in excluded and (path == wt_str or path.startswith(wt_str + "/"))
        for p, path in cwds
    )


def liveness_refusal(wt: Path, *, exclude_ancestors: bool = False) -> Optional[str]:
    """L1 + L2 reason if wt is in use, else None. Callers hold gc_lock_key(wt), which
    serializes gc and teardown but cannot stop a new process entering wt afterwards."""
    if has_running_process_in(wt, exclude_ancestors=exclude_ancestors):
        return L1_REASON
    if is_container_mounting(wt):
        return L2_REASON
    return None


DOCKER_DAEMON_DOWN = ("is the docker daemon running", "if the daemon is running")


def is_container_mounting(wt: Path) -> bool:
    """L2: True if a running container mounts wt.

    Fails closed like L1: if docker is installed but cannot be queried (timeout,
    error, unknown non-zero exit), wt is treated as mounted. Only a missing docker
    CLI or a daemon that plainly is not running counts as "no containers".
    """
    try:
        cp = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, check=False, timeout=5)
        if cp.returncode != 0:
            if any(m in cp.stderr.lower() for m in DOCKER_DAEMON_DOWN):
                return False
            raise RuntimeError(f"docker ps exited {cp.returncode}: {cp.stderr.strip()[:200]}")
        cids = cp.stdout.split()
        if not cids:
            return False
        inspect_cp = subprocess.run(
            ["docker", "inspect", "--format", "{{range .Mounts}}{{println .Source}}{{end}}"] + cids,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        gone = all("no such object" in ln.lower() for ln in inspect_cp.stderr.splitlines() if ln.strip())
        if inspect_cp.returncode != 0 and not (gone and inspect_cp.stderr.strip()):
            raise RuntimeError(f"docker inspect exited {inspect_cp.returncode}: {inspect_cp.stderr.strip()[:200]}")
    except FileNotFoundError:
        return False
    except Exception as e:
        print(f"psrw: docker check failed ({e}); treating {wt} as mounted", file=sys.stderr)
        return True
    wt_str = str(wt.resolve())
    for line in inspect_cp.stdout.splitlines():
        if not line.strip():
            continue
        m = os.path.realpath(line.strip())
        # a mount of the worktree, inside it, or of a folder containing it (repo root, $HOME);
        # host-root mounts (cadvisor, node-exporter) would otherwise block every worktree
        if m == wt_str or m.startswith(wt_str + "/") or (m != "/" and wt_str.startswith(m + "/")):
            return True
    return False


def is_modified_recently(wt: Path, gitdir: Optional[Path], idle_seconds: float) -> bool:
    """L3: Return True if any file in gitdir or tracked tree was modified recently."""
    now = time.time()
    cutoff = now - idle_seconds

    # Check gitdir
    if gitdir and gitdir.exists():
        try:
            for root, _, files in os.walk(gitdir):
                for f in files:
                    fp = os.path.join(root, f)
                    if os.path.getmtime(fp) > cutoff:
                        return True
        except OSError:
            pass

    # Check wt mtime
    try:
        if os.path.getmtime(wt) > cutoff:
            return True
    except OSError:
        pass

    return False


def removable(
    repo: Path,
    wt: Path,
    *,
    catalog_entries: Optional[list] = None,
    idle_window_hours: float = 24.0,
    skip_liveness: bool = False,
    allowlist: Optional[set] = None,
) -> Tuple[bool, str]:
    """Evaluate all S1–S8 and L1–L3 safety checks.

    Returns (True, "removable") or (False, "<named refusal reason>").
    """
    repo = Path(repo).resolve()
    wt = Path(wt).resolve()
    effective_allowlist = allowlist or DEFAULT_ALLOWLIST

    # S1: Identity
    if wt.name == "_release":
        return False, "S1: identity is _release worktree"
    if wt == repo:
        return False, "S1: path is main repository checkout"
    expected_parent = (repo / ".claude" / "worktrees").resolve()
    if wt.parent.resolve() != expected_parent:
        return False, f"S1: path is not directly under {expected_parent}"

    # Gitdir & Marker check
    gitdir = get_worktree_gitdir(wt)
    if not gitdir or not gitdir.exists():
        return False, "S1: cannot resolve linked worktree gitdir"

    marker = get_working_feature_marker(wt, gitdir)
    if not marker or not marker.get("feature"):
        return False, "S2: missing or invalid working-feature.json marker"

    feature_id = marker["feature"]

    # S2: Catalog Status
    # Look up catalog in _release worktree first, then repo root
    release_cat = repo / ".claude" / "worktrees" / "_release" / ".claude" / "refined_backlog" / "_catalog.json"
    root_cat = repo / ".claude" / "refined_backlog" / "_catalog.json"

    entry = None
    if catalog_entries:
        for e in catalog_entries:
            if e.get("id") == feature_id:
                entry = e
                break
    if not entry and release_cat.is_file():
        entry = find_entry(release_cat, feature_id)
    if not entry and root_cat.is_file():
        entry = find_entry(root_cat, feature_id)

    if not entry:
        return False, f"S2: feature {feature_id} not found in catalog"

    status = entry.get("status")
    if status not in ("shipped", "promoted"):
        return False, f"S2: feature {feature_id} status is '{status}' (must be shipped or promoted)"

    # S3: Nothing beyond what shipped
    shipped_sha = entry.get("shipped_sha")
    if not shipped_sha:
        return False, f"S3: feature {feature_id} missing shipped_sha in catalog"

    try:
        cp_ahead = git_run(wt, "rev-list", "--count", f"{shipped_sha}..HEAD", check=False)
        if cp_ahead.returncode != 0:
            return False, f"S3: cannot verify commit ancestry against shipped_sha {shipped_sha[:8]}"
        ahead_count = int(cp_ahead.stdout.strip())
        if ahead_count > 0:
            return False, f"S3: worktree HEAD has {ahead_count} unpushed/unshipped commit(s) beyond shipped_sha"
    except Exception as e:
        return False, f"S3: git error checking ancestry: {e}"

    # Non-overridable checks (S6-S8, L1, L2) run before S4, S5 and L3, which --force may override.
    # S6: No operation in progress
    op_indicators = ["MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "AUTO_MERGE",
                     "rebase-apply", "rebase-merge", "sequencer"]
    for op in op_indicators:
        if (gitdir / op).exists():
            return False, f"S6: git operation in progress ({op} exists)"

    # S7: Not pinned / locked
    if is_worktree_locked(repo, wt):
        return False, "S7: worktree is locked (pinned by user/system)"

    # S8: Attached HEAD
    try:
        cp_head = git_run(wt, "symbolic-ref", "-q", "HEAD", check=False)
        if cp_head.returncode != 0:
            return False, "S8: worktree has detached HEAD"
    except Exception as e:
        return False, f"S8: error checking symbolic-ref: {e}"

    # L1: Process cwd, L2: Container mount
    if not skip_liveness:
        live = liveness_refusal(wt)
        if live:
            return False, live

    # S4: Tracked and untracked clean
    try:
        cp_status = git_run(wt, "status", "--porcelain", "--untracked-files=all", check=False)
        if cp_status.stdout.strip():
            return False, "S4: worktree has uncommitted tracked or untracked changes"
    except Exception as e:
        return False, f"S4: error checking git status: {e}"

    # S5: Ignored files regenerable
    try:
        for rel_path in list_ignored_entries(wt):
            if not is_ignored_entry_allowlisted(wt, rel_path, effective_allowlist):
                return False, f"S5: non-allowlisted ignored file present: {rel_path}"
    except Exception as e:
        return False, f"S5: error checking ignored files: {e}"

    # L3: Idle window
    if not skip_liveness and idle_window_hours > 0:
        if is_modified_recently(wt, gitdir, idle_window_hours * 3600.0):
            return False, f"L3: worktree modified within idle window ({idle_window_hours}h)"

    return True, "removable"
