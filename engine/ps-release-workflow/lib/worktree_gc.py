"""worktree_gc — Shared safety core for worktree garbage collection and teardown.

Implements safety checks S1–S8 and liveness checks L1–L3 per Thinker architectural ruling.
"""
import fnmatch
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from lib.catalog import find_entry, list_entries
from lib.git_ops import _run as git_run, GitError, _is_native_binary_fd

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
    ".docker-data",
}

# Disposable state/data dirs: they must hold no symlink anywhere, not just at the top.
# Package caches (node_modules, .venv) legitimately contain internal symlinks, so they are not here.
STRICT_NO_INTERNAL_SYMLINK_ALLOWLIST = frozenset({".claude/state", ".docker-data"})

L1_REASON = "L1: an active process has its current working directory inside worktree"
L2_REASON = "L2: an active container mounts this worktree"

IDENTICAL_MAX_FILE_BYTES = 16 * 1024 * 1024
IDENTICAL_MAX_TOTAL_BYTES = 64 * 1024 * 1024
IDENTICAL_MAX_DIR_FILES = 500
IDENTICAL_MAX_DIR_ENTRIES = 1000
IDENTICAL_MAX_DIR_DEPTH = 32
_COMPARE_CHUNK_BYTES = 65536


def _files_byte_identical(
    wt_file: Path, repo_file: Path, *, max_file_bytes: int = IDENTICAL_MAX_FILE_BYTES
) -> Tuple[bool, int]:
    """Return (True, size_bytes) iff both paths are real non-symlink regular files with
    identical bytes and size <= max_file_bytes. Uses O_NOFOLLOW|O_NONBLOCK + fstat to
    defend against symlink/FIFO TOCTOU swaps. Never logs file contents."""
    wt_fd = -1
    repo_fd = -1
    try:
        wt_fd = os.open(wt_file, _FILE_FLAGS)
        repo_fd = os.open(repo_file, _FILE_FLAGS)
        return _fds_identical(wt_fd, repo_fd, max_file_bytes)
    except OSError:
        return False, 0
    finally:
        _close(wt_fd, repo_fd)


def _contained_files_identical(wt: Path, repo: Path, parts: tuple[str, ...]) -> Tuple[bool, int]:
    """_files_byte_identical for `parts` under both roots, opened via _open_beneath so no
    directory component on either side can be swapped for a symlink mid-check."""
    wt_fd = -1
    repo_fd = -1
    try:
        wt_fd = _open_beneath(wt, parts)
        repo_fd = _open_beneath(repo, parts)
        return _fds_identical(wt_fd, repo_fd, IDENTICAL_MAX_FILE_BYTES)
    except OSError:
        return False, 0
    finally:
        _close(wt_fd, repo_fd)


def _close(*fds: int) -> None:
    for fd in fds:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _fds_identical(wt_fd: int, repo_fd: int, max_file_bytes: int) -> Tuple[bool, int]:
    try:
        wt_st = os.fstat(wt_fd)
        repo_st = os.fstat(repo_fd)
        if not stat.S_ISREG(wt_st.st_mode) or not stat.S_ISREG(repo_st.st_mode):
            return False, 0
        if wt_st.st_size != repo_st.st_size or wt_st.st_size > max_file_bytes:
            return False, 0
        if (wt_st.st_dev, wt_st.st_ino) == (repo_st.st_dev, repo_st.st_ino):
            if wt_st.st_nlink < 2:
                return False, 0
            return True, wt_st.st_size
        expected = wt_st.st_size
        wt_read = 0
        repo_read = 0
        while True:
            wt_chunk = os.read(wt_fd, _COMPARE_CHUNK_BYTES)
            repo_chunk = os.read(repo_fd, _COMPARE_CHUNK_BYTES)
            wt_read += len(wt_chunk)
            repo_read += len(repo_chunk)
            if wt_chunk != repo_chunk:
                return False, 0
            if not wt_chunk:
                break
            if wt_read > expected or repo_read > expected:
                return False, 0
        if wt_read != expected or repo_read != expected:
            return False, 0
        return True, expected
    except OSError:
        return False, 0


def _tree_identical_to_repo(wt: Path, repo: Path, norm_rel: str) -> bool:
    """Return True iff every regular file under `wt / norm_rel` has an identical regular
    counterpart at `repo / norm_rel` (within strict containment, symlink, depth, entry,
    file-count, and byte caps). Fails closed on any mismatch, special file, or OSError."""
    try:
        if wt.resolve() == repo.resolve():
            return False
        wt_root = _contained_non_symlink_path(wt, norm_rel)
        repo_root = _contained_non_symlink_path(repo, norm_rel)
        if wt_root is None or repo_root is None:
            return False
        wt_st = os.lstat(wt_root)
        if stat.S_ISREG(wt_st.st_mode):
            ok, _ = _contained_files_identical(wt, repo, _split_rel(norm_rel))
            return ok
        if not stat.S_ISDIR(wt_st.st_mode):
            return False
        repo_st = os.lstat(repo_root)
        if not stat.S_ISDIR(repo_st.st_mode):
            return False

        stack: list[tuple[Path, str, int]] = [(wt_root, norm_rel, 0)]
        total_entries = 0
        total_files = 0
        total_bytes = 0
        while stack:
            cur_dir, cur_rel, depth = stack.pop()
            if depth > IDENTICAL_MAX_DIR_DEPTH:
                return False
            with os.scandir(cur_dir) as it:
                for entry in it:
                    total_entries += 1
                    if total_entries > IDENTICAL_MAX_DIR_ENTRIES:
                        return False
                    if entry.is_symlink():
                        return False
                    st = entry.stat(follow_symlinks=False)
                    child_rel = f"{cur_rel}/{entry.name}"
                    if stat.S_ISDIR(st.st_mode):
                        if depth + 1 > IDENTICAL_MAX_DIR_DEPTH:
                            return False
                        stack.append((Path(entry.path), child_rel, depth + 1))
                    elif stat.S_ISREG(st.st_mode):
                        total_files += 1
                        if total_files > IDENTICAL_MAX_DIR_FILES:
                            return False
                        if st.st_size > IDENTICAL_MAX_FILE_BYTES or total_bytes + st.st_size > IDENTICAL_MAX_TOTAL_BYTES:
                            return False
                        ok, sz = _contained_files_identical(wt, repo, _split_rel(child_rel))
                        if not ok:
                            return False
                        total_bytes += sz
                        if total_bytes > IDENTICAL_MAX_TOTAL_BYTES:
                            return False
                    else:
                        return False
        return True
    except OSError:
        return False


_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _split_rel(rel_path: str) -> Optional[tuple[str, ...]]:
    norm_rel = rel_path.rstrip("/")
    if not norm_rel or norm_rel.startswith("/"):
        return None
    parts = Path(norm_rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    return parts


def _parent_dir_fd(root: Path, parts: tuple[str, ...]) -> int:
    """fd of the directory holding parts[-1], walked from `root` one component at a time
    with O_NOFOLLOW|O_DIRECTORY, so no ancestor can be a symlink. Raises OSError."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_beneath(root: Path, parts: Optional[tuple[str, ...]]) -> int:
    """Open root/parts as a regular file with no symlink anywhere below `root`. Raises OSError."""
    if parts is None:
        raise OSError("invalid relative path")
    parent = _parent_dir_fd(root, parts)
    try:
        return os.open(parts[-1], _FILE_FLAGS, dir_fd=parent)
    finally:
        os.close(parent)


def _contained_non_symlink_path(wt: Path, rel_path: str) -> Optional[Path]:
    """Return `wt / rel_path` only if it exists and neither it nor any ancestor below `wt`
    is a symlink; O(depth), via dir_fd walk. Fails closed (None) on traversal or OSError."""
    parts = _split_rel(rel_path)
    if parts is None:
        return None
    try:
        parent = _parent_dir_fd(wt, parts)
        try:
            st = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        finally:
            os.close(parent)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    return wt.joinpath(*parts)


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
    wt: Path,
    rel_path: str,
    allowlist: set[str] | frozenset[str] = DEFAULT_ALLOWLIST,
    *,
    repo: Optional[Path] = None,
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
        elif any(part == pattern or fnmatch.fnmatch(part, pattern) for part in parts) or fnmatch.fnmatch(
            norm_rel, pattern
        ):
            target = _contained_non_symlink_path(wt, norm_rel)
            if target is None:
                continue
            if any(part in STRICT_NO_INTERNAL_SYMLINK_ALLOWLIST for part in parts) and _tree_has_symlink(target):
                continue
            return True

    if rel_path.endswith("/"):
        target = _contained_non_symlink_path(wt, norm_rel)
        if target is not None:
            try:
                if _is_empty_dir_tree(target, wt.resolve()):
                    return True
            except OSError:
                return False

    if not rel_path.endswith("/") and _is_contained_native_binary(wt, norm_rel):
        return True

    if repo is not None and _tree_identical_to_repo(wt, repo, norm_rel):
        return True
    return False


def _is_contained_native_binary(wt: Path, norm_rel: str) -> bool:
    """A compiled executable (`go build -o app`) is rebuildable output, never hand-edited
    work. Read through the _open_beneath fd, so a swapped-in symlink cannot redirect it.
    third_party/ holds vendored prebuilts that may not be rebuildable: never discarded here."""
    if any(part.lower() == "third_party" for part in Path(norm_rel).parts):
        return False
    try:
        fd = _open_beneath(wt, _split_rel(norm_rel))
    except OSError:
        return False
    try:
        return _is_native_binary_fd(fd, Path(norm_rel).name)
    finally:
        os.close(fd)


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


def list_running_processes_in(wt: Path, *, exclude_ancestors: bool = False) -> Optional[list[tuple[int, str]]]:
    """L1: sorted (pid, command) of processes other than this one or its parent with cwd under wt.

    exclude_ancestors also skips the whole ancestor chain: only for tearing down
    the caller's own worktree (shell -> psrw -> ship run from inside it), never
    for other worktrees, where an ancestor sitting there is a live session.
    lsof runs from / so it never reports itself. Fails closed: None if lsof cannot
    run, errors, or lists no processes at all.
    """
    try:
        cp = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-R", "-FpcRn"],
            cwd="/",  # else lsof, our child, would report its own inherited cwd
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"psrw: lsof failed ({e}); treating {wt} as in use", file=sys.stderr)
        return None

    parents: dict[int, int] = {}
    cwds: list[tuple[int, str, str]] = []
    pid = None
    cmd = ""
    for line in cp.stdout.splitlines():
        tag, val = line[:1], line[1:]
        try:
            if tag == "p":
                pid, cmd = int(val), ""
            elif tag == "c":
                cmd = val
            elif tag == "R" and pid is not None:
                parents[pid] = int(val)
            elif tag == "n" and pid is not None:
                cwds.append((pid, cmd, val))
        except ValueError:
            cwds = []
            break
    if cp.returncode != 0 or not cwds:
        print(f"psrw: lsof exited {cp.returncode} with no usable output; treating {wt} as in use",
              file=sys.stderr)
        return None

    excluded = {os.getpid(), os.getppid()}
    if exclude_ancestors:
        cur = parents.get(os.getppid(), 0)
        while cur > 1 and cur not in excluded:
            excluded.add(cur)
            cur = parents.get(cur, 0)

    wt_str = str(Path(wt).resolve())
    return sorted({
        (p, c) for p, c, path in cwds
        if p not in excluded and (path == wt_str or path.startswith(wt_str + "/"))
    })


def has_running_process_in(wt: Path, *, exclude_ancestors: bool = False) -> bool:
    """L1: True if a process is in wt or lsof could not tell (see list_running_processes_in)."""
    procs = list_running_processes_in(wt, exclude_ancestors=exclude_ancestors)
    return procs is None or bool(procs)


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
    """L2: True if any container, running or stopped, mounts wt (a stopped DB container
    still owns its `.docker-data/` volume).

    Fails closed like L1: if docker is installed but cannot be queried (timeout,
    error, unknown non-zero exit), wt is treated as mounted. Only a missing docker
    CLI or a daemon that plainly is not running counts as "no containers", and not
    even then when wt holds `.docker-data/`: a stopped daemon hides the container that owns it.
    """
    has_docker_data = os.path.lexists(wt / ".docker-data")
    try:
        cp = subprocess.run(["docker", "ps", "-a", "-q"], capture_output=True, text=True, check=False, timeout=5)
        if cp.returncode != 0:
            if any(m in cp.stderr.lower() for m in DOCKER_DAEMON_DOWN):
                if has_docker_data:
                    print(f"psrw: docker daemon is down; treating {wt} (.docker-data) as mounted", file=sys.stderr)
                return has_docker_data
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
        return has_docker_data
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
    """L3: Return True if any file in gitdir or the worktree dir itself was modified
    recently. Fails closed: anything unreadable counts as recent."""
    cutoff = time.time() - idle_seconds

    def unreadable(err: OSError) -> None:
        raise err

    try:
        if gitdir and gitdir.exists():
            for root, _, files in os.walk(gitdir, onerror=unreadable):
                for f in files:
                    if os.path.getmtime(os.path.join(root, f)) > cutoff:
                        return True
        if os.path.getmtime(wt) > cutoff:
            return True
    except OSError:
        return True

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
            if not is_ignored_entry_allowlisted(wt, rel_path, effective_allowlist, repo=repo):
                return False, f"S5: non-allowlisted ignored file present: {rel_path}"
    except Exception as e:
        return False, f"S5: error checking ignored files: {e}"

    # L3: Idle window
    if not skip_liveness and idle_window_hours > 0:
        if is_modified_recently(wt, gitdir, idle_window_hours * 3600.0):
            return False, f"L3: worktree modified within idle window ({idle_window_hours}h)"

    return True, "removable"
