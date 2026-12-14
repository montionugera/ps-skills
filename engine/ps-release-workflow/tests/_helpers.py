"""Shared helpers for the engine test-suite. Not a test module."""
import contextlib
import os
import subprocess
from pathlib import Path


def git(cwd: Path, *args: str) -> str:
    """Run `git <args>` in cwd; return stripped stdout; fail loudly with git's stderr."""
    cp = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert cp.returncode == 0, f"git {' '.join(args)} failed: {cp.stderr}"
    return cp.stdout.strip()


def gc_lock_held(repo: Path, wt: Path) -> bool:
    """True if the per-worktree gc lock is currently held (flock conflicts per open file)."""
    import fcntl
    from lib.state import _lock_path
    from lib.worktree_gc import gc_lock_key

    with open(_lock_path(gc_lock_key(repo, wt)), "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False


@contextlib.contextmanager
def full_heavy_pool(monkeypatch, holder: str = "99999 gate2 some-other-repo"):
    """One heavy slot, held by someone else, and a 0.2 s wait: every heavy gate times out."""
    import fcntl
    from lib import gate_lock

    monkeypatch.setenv("PSRW_GATE_SLOTS", "1")
    monkeypatch.setenv("PSRW_GATE_LOCK_TIMEOUT", "0.2")
    lock_dir = gate_lock._lock_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir / "slot0.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, f"{holder}\n".encode())
        yield
    finally:
        os.close(fd)
