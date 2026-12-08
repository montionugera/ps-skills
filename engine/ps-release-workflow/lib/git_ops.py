import json
import math
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterable
from fnmatch import fnmatchcase
from pathlib import Path

DEFAULT_FETCH_TIMEOUT = 30.0


class GitError(Exception):
    """Raised when a git command fails."""


def fetch_timeout(timeout: float | None = None) -> float:
    """Return git fetch timeout in seconds (PSRW_GIT_FETCH_TIMEOUT, default 30s)."""
    if timeout is not None:
        return float(timeout)
    raw = os.environ.get("PSRW_GIT_FETCH_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_FETCH_TIMEOUT


def _run(
    cwd: Path, *args: str, check: bool = True, timeout: float | None = None
) -> subprocess.CompletedProcess:
    try:
        cp = subprocess.run(
            ["git"] + list(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        msg = f"git {' '.join(args)} timed out after {timeout}s"
        if check:
            raise GitError(msg) from e
        stderr = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        stdout = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return subprocess.CompletedProcess(
            ["git"] + list(args),
            returncode=124,
            stdout=stdout,
            stderr=f"{stderr}\n{msg}".strip() if stderr else msg,
        )
    if check and cp.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {cp.stderr}")
    return cp


def current_branch(cwd: Path) -> str:
    return _run(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def branch_exists(cwd: Path, name: str) -> bool:
    cp = _run(cwd, "rev-parse", "--verify", name, check=False)
    return cp.returncode == 0


def is_dirty(cwd: Path) -> bool:
    return bool(_run(cwd, "status", "--porcelain").stdout.strip())


def create_branch(cwd: Path, name: str, start_point: str = "HEAD") -> None:
    _run(cwd, "branch", name, start_point)


def commit_all(cwd: Path, message: str) -> None:
    """Test helper only: `git add -A` sweeps in whatever else is dirty in `cwd`.

    Scripts commit with commit_paths; tests/test_commit_own_paths.py enforces it.
    """
    _run(cwd, "add", "-A")
    _run(cwd, "commit", "--no-verify", "-m", message)


_SECRET_AND_BUILD_EXCLUDES = (
    "secrets/", "*.prod", ".env*.prod", "*.key", "*.pem", "*secret*.json", ".build/", ".docker-data/",
    "third_party/",
)

_MACHO_BYTEORDER = {
    b"\xfe\xed\xfa\xce": "big", b"\xfe\xed\xfa\xcf": "big",
    b"\xce\xfa\xed\xfe": "little", b"\xcf\xfa\xed\xfe": "little",
}
_FAT_BYTEORDER = {b"\xca\xfe\xba\xbe": "big", b"\xbe\xba\xfe\xca": "little"}
_MH_EXECUTE = 2
_ET_EXEC, _ET_DYN = 2, 3

_WT_DEFAULT_EXCLUDES = "step.copy-ignored.exclude=" + json.dumps([
    ".DS_Store", ".venv/", "venv/", "__pycache__/", ".pytest_cache/",
    ".mypy_cache/", ".ruff_cache/", ".pnpm-store/", "playwright-report/",
    "test-results/", "tmp/", "*.log", "scheduled_tasks.lock",
    ".claude/", ".claude/state/", ".claude/worktrees/",
    *_SECRET_AND_BUILD_EXCLUDES,
])

_WARM_CACHE_MARKERS = (
    "node_modules",
    "target",
    "graft",
    ".svelte-kit",
    ".next",
    ".turbo",
    "vendor",
)


def _dirty_lines(cwd: Path, *paths: str) -> set[str]:
    out = _run(cwd, "--literal-pathspecs", "status", "--porcelain", "--untracked-files=all",
               "--", *paths).stdout
    return set(out.splitlines())


def commit_paths(cwd: Path, message: str, paths: Iterable[str], verify: bool = False) -> bool:
    """Commit changes under `paths` and nothing else; True if a commit was made.

    Use this instead of commit_all in a checkout that can hold other people's
    work or untracked build output. Paths with no changes are skipped, so a path
    that does not exist is fine. Hooks are skipped unless `verify` is set, as
    psrw's bookkeeping commits always have been. Other dirty files are left
    alone and named in one warning on stderr.
    """
    paths = [str(p) for p in paths]
    changed = [p for p in paths if _dirty_lines(cwd, p)]
    if not changed:
        return False
    others = _dirty_lines(cwd) - _dirty_lines(cwd, *changed)
    if others:
        names = sorted(line[3:] for line in others)
        more = f" (+{len(names) - 10} more)" if len(names) > 10 else ""
        print(f"WARNING: left {len(names)} unrelated uncommitted file(s) in {cwd} "
              f"untouched: {', '.join(names[:10])}{more}", file=sys.stderr)
    _run(cwd, "--literal-pathspecs", "add", "-A", "--", *changed)
    _run(cwd, "--literal-pathspecs", "commit", *([] if verify else ["--no-verify"]),
         "-m", message, "--", *changed)
    return True


def _is_secret_or_build(name: str) -> bool:
    # Lower-cased: git ignores case on macOS (core.ignorecase), so `Secrets/` or `cert.PEM` would slip past.
    name = name.lower()
    return any(name == p[:-1] if p.endswith("/") else fnmatchcase(name, p) for p in _SECRET_AND_BUILD_EXCLUDES)


def _is_macho_executable(head: bytes) -> bool:
    order = _MACHO_BYTEORDER.get(head[:4])
    return order is not None and int.from_bytes(head[12:16], order) == _MH_EXECUTE


def _is_native_binary(path: Path) -> bool:
    """True for a regular, non-symlink compiled executable (see _is_native_binary_fd)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return _is_native_binary_fd(fd, path.name)
    finally:
        os.close(fd)


def _is_native_binary_fd(fd: int, name: str) -> bool:
    """True if the already-open `fd` is a regular compiled executable: thin Mach-O MH_EXECUTE,
    a fat binary whose first slice is one, or ELF ET_EXEC / executable non-.so PIE. Libraries
    (.dylib, .so, .o) and Java .class files (same 0xcafebabe magic as fat) are kept. The
    caller owns `fd`; reading through it means no path is re-resolved after it was opened."""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        head = os.pread(fd, 20, 0)
        executable = bool(st.st_mode & 0o111)
        if head[:4] == b"\x7fELF" and len(head) >= 18:
            e_type = int.from_bytes(head[16:18], "little" if head[5] == 1 else "big")
            return e_type == _ET_EXEC or (e_type == _ET_DYN and executable and ".so" not in name)
        fat_order = _FAT_BYTEORDER.get(head[:4])
        if fat_order and executable and len(head) >= 20:
            slice_offset = int.from_bytes(head[16:20], fat_order)
            return _is_macho_executable(os.pread(fd, 16, slice_offset))
        return _is_macho_executable(head)
    except OSError:
        return False


def _warn_strip(path: object, err: object) -> None:
    print(f"WARNING: could not strip {path} from the new worktree: {err}", file=sys.stderr)


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
            if path.exists():
                _warn_strip(path, "some files could not be removed")
        else:
            path.unlink(missing_ok=True)
    except OSError as e:
        _warn_strip(path, e)


def _strip_copied_secrets(target_dir: Path) -> None:
    """Remove secrets, `.build/`, `.docker-data/` and compiled native executables that
    `wt step copy-ignored` let through. Executables go only when git names the file itself
    (`joy-companion`, `runner/joy-runner`): inside a collapsed ignored dir they belong to a
    tool cache (Pods/, .tox/) that needs them.

    wt's excludes only match the entries git lists, so a collapsed ignored parent (`packages/`) is copied whole,
    `packages/swift/.build/` included. A fresh worktree's untracked entries are exactly what wt copied, and
    `ls-files --others` never lists a tracked file, so nothing tracked can be removed here. Warm caches are left
    alone: their third-party files (cert bundles, test keys) are not ours to strip.
    """
    cp = subprocess.run(["git", "ls-files", "-z", "--others", "--directory"], cwd=target_dir, capture_output=True)
    if cp.returncode != 0:
        _warn_strip(target_dir, os.fsdecode(cp.stderr).strip() or f"git ls-files exited {cp.returncode}")
        return
    for entry in filter(None, os.fsdecode(cp.stdout).split("\0")):
        parts = Path(entry.rstrip("/")).parts
        if any(part in _WARM_CACHE_MARKERS for part in parts):
            continue
        path = target_dir.joinpath(*parts)
        if any(_is_secret_or_build(part) for part in parts) or _is_native_binary(path):
            _remove(path)
            continue
        if not path.is_dir() or path.is_symlink():
            continue
        for root, dirs, files in os.walk(path, onerror=lambda e: _warn_strip(e.filename, e)):
            for d in list(dirs):
                if _is_secret_or_build(d):
                    _remove(Path(root) / d)
                if d in _WARM_CACHE_MARKERS or d == ".git" or _is_secret_or_build(d):
                    dirs.remove(d)
            for f in files:
                if _is_secret_or_build(f):
                    _remove(Path(root) / f)


def _seed_graft_if_present(parent_dir: Path, target_dir: Path) -> None:
    """Seed gitignored caches (node_modules, target, graft, etc.) via APFS reflink (`wt step copy-ignored`),
    falling back to `graft build` when `graft/` was not already copied."""
    has_warm_caches = any((parent_dir / m).exists() for m in _WARM_CACHE_MARKERS)
    if has_warm_caches and shutil.which("wt"):
        had_claude_state = (target_dir / ".claude" / "state").exists()
        try:
            subprocess.run(
                [
                    "wt",
                    "-C",
                    str(target_dir),
                    "--config-set",
                    _WT_DEFAULT_EXCLUDES,
                    "step",
                    "copy-ignored",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except Exception:
            pass
        # When `.claude/` contains only `.claude/state/`, git collapses the ignored directory
        # to `.claude/` and `wt step copy-ignored` copies `.claude` recursively. Strip any
        # copied host-local claim ledger so linked worktrees never inherit main's claims.json.
        if not had_claude_state and (target_dir / ".claude" / "state").exists():
            shutil.rmtree(target_dir / ".claude" / "state", ignore_errors=True)
        _strip_copied_secrets(target_dir)

    if (parent_dir / "graft").is_dir() and not (target_dir / "graft").is_dir() and shutil.which("graft"):
        try:
            subprocess.run(
                ["graft", "build"],
                cwd=str(target_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass


def add_worktree(cwd: Path, path: Path, branch: str) -> None:
    _run(cwd, "worktree", "add", str(path), branch)
    _seed_graft_if_present(cwd, path)


def add_worktree_new_branch(
    cwd: Path, path: Path, new_branch: str, start_point: str = "HEAD", no_track: bool = False
) -> None:
    track = ["--no-track"] if no_track else []
    _run(cwd, "worktree", "add", *track, "-b", new_branch, str(path), start_point)
    _seed_graft_if_present(cwd, path)


def has_origin(cwd: Path) -> bool:
    """True if an `origin` remote is configured (False in local-only repos/tests)."""
    return _run(cwd, "remote", "get-url", "origin", check=False).returncode == 0


def fetch_and_ff_main(cwd: Path, remote: str = "origin", branch: str = "main") -> None:
    """Fetch and fast-forward local <branch> to <remote>/<branch>.

    PR-based promote advances ONLY the remote (the squash-merge happens on the
    host); local main is never pulled. Cutting a new release branch from a stale
    local main then silently misses the just-promoted release. Calling this
    before branching guarantees the base carries the latest promoted work, and
    raises (non-ff) instead of silently using a diverged local main.
    """
    if not has_origin(cwd):
        return
    _run(cwd, "fetch", remote, branch, timeout=fetch_timeout())
    _run(cwd, "checkout", branch)
    _run(cwd, "merge", "--ff-only", f"{remote}/{branch}")


def remove_worktree(cwd: Path, path: Path, force: bool = False) -> None:
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(path))
    _run(cwd, *args)


def delete_branch_local(cwd: Path, name: str, force: bool = True) -> None:
    flag = "-D" if force else "-d"
    _run(cwd, "branch", flag, name)


def delete_branch_remote(cwd: Path, name: str, remote: str = "origin") -> None:
    _run(cwd, "push", remote, "--delete", name, check=False)  # tolerate missing


def push(cwd: Path, ref: str = "HEAD", remote: str = "origin") -> None:
    if not has_origin(cwd):
        return
    _run(cwd, "push", remote, ref)


def has_origin(cwd: Path) -> bool:
    """True if an `origin` remote is configured (False in local-only repos/tests)."""
    return _run(cwd, "remote", "get-url", "origin", check=False).returncode == 0


def is_ancestor(cwd: Path, ancestor: str, descendant: str = "HEAD") -> bool:
    """True if ancestor commit is reachable from descendant."""
    return _run(cwd, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def unmerged_files(cwd: Path) -> list[str]:
    """List conflicting / unmerged files in the current worktree."""
    out = _run(cwd, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip()
    return [line.strip() for line in out.splitlines() if line.strip()]


def rev_parse(cwd: Path, rev: str) -> str:
    """Resolve revision or ref to full 40-char SHA."""
    return _run(cwd, "rev-parse", rev).stdout.strip()


def diff_names(cwd: Path, a: str, b: str) -> list[str]:
    """List file names changed between two revisions."""
    out = _run(cwd, "diff", "--name-only", a, b, check=False).stdout.strip()
    return [line.strip() for line in out.splitlines() if line.strip()]


def rev_count(cwd: Path, rev_range: str) -> int:
    """Count commits in revision range, e.g. 'HEAD..origin/main'."""
    out = _run(cwd, "rev-list", "--count", rev_range, check=False).stdout.strip()
    try:
        return int(out)
    except ValueError:
        return 0

