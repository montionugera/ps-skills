"""Machine-wide counting lock so only N heavy gates run at once.

flock is released by the kernel when the process dies, so a crashed gate
never leaves a stale lock.
"""
import contextlib
import fcntl
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_DEFAULT_LOCK_DIR = Path.home() / ".cache/psrw/gate-locks"
LOCK_DIR = _DEFAULT_LOCK_DIR
SLOTS = 2
DEFAULT_TIMEOUT = 120.0
SWAP_PRESSURE = 0.70
SWAP_CRITICAL = 0.85
_UNIT_MB = {"K": 1 / 1024, "M": 1.0, "G": 1024.0}
_announced = False


def _lock_dir() -> Path:
    if LOCK_DIR != _DEFAULT_LOCK_DIR:
        return Path(LOCK_DIR)
    env_dir = os.environ.get("PSRW_GATE_LOCK_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".cache/psrw/gate-locks"


def _simulator_booted() -> bool:
    if not shutil.which("xcrun"):
        return False
    try:
        out = subprocess.run(["xcrun", "simctl", "list", "devices", "booted"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "(Booted)" in out


def _swap_used_fraction():
    """Fraction of swap in use, or None when there is no swap or it cannot be read."""
    if sys.platform == "darwin":
        sysctl_bin = shutil.which("sysctl") or (
            "/usr/sbin/sysctl" if Path("/usr/sbin/sysctl").is_file() else "sysctl"
        )
        try:
            out = subprocess.run([sysctl_bin, "-n", "vm.swapusage"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"total = ([\d.]+)([KMG])\s+used = ([\d.]+)([KMG])", out)
        if not m:
            return None
        total = float(m[1]) * _UNIT_MB[m[2]]
        used = float(m[3]) * _UNIT_MB[m[4]]
    else:
        try:
            info = dict(re.findall(r"^(Swap\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
            total = float(info["SwapTotal"])
            used = total - float(info["SwapFree"])
        except (OSError, KeyError, ValueError):
            return None
    return used / total if total > 0 else None


def _auto_slots():
    if _simulator_booted():
        return 1, "an iOS simulator is booted"
    swap = _swap_used_fraction()
    if swap is not None and swap > SWAP_PRESSURE:
        return 1, f"swap {swap:.0%} used (> {SWAP_PRESSURE:.0%})"
    return 2, "no booted simulator, swap " + ("unknown" if swap is None else f"{swap:.0%} used")


def _slots_from_env():
    global _announced
    if SLOTS != 2:
        return SLOTS
    raw = os.environ.get("PSRW_GATE_SLOTS", "").strip()
    clamped = False
    try:
        env_slots = max(1, int(raw))
        swap = _swap_used_fraction() if env_slots >= 2 else None
        if swap is not None and swap > SWAP_CRITICAL:
            slots = 1
            clamped = True
            reason = (
                f"swap {swap:.0%} used (> {SWAP_CRITICAL:.0%}, "
                f"clamped from PSRW_GATE_SLOTS={env_slots})"
            )
        else:
            slots, reason = env_slots, "PSRW_GATE_SLOTS"
    except ValueError:
        slots, reason = _auto_slots()
        if raw:
            reason += f" (ignored invalid PSRW_GATE_SLOTS={raw!r})"
    if not _announced or (clamped and _announced != "clamped"):
        print(f"[gate-lock] {slots} gate slot(s): {reason}", file=sys.stderr)
        _announced = "clamped" if clamped else True
    return slots


def _timeout_from_env(timeout=None) -> float:
    if timeout is not None:
        return float(timeout)
    raw = os.environ.get("PSRW_GATE_LOCK_TIMEOUT")
    if raw:
        try:
            return max(0.1, float(raw))
        except ValueError:
            pass
    return DEFAULT_TIMEOUT


def _active_holders(lock_dir: Path, slots: int) -> str:
    holders = []
    for i in range(slots):
        p = lock_dir / f"slot{i}.lock"
        try:
            txt = p.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                holders.append(f"slot{i}={txt}")
        except OSError:
            pass
    return ", ".join(holders) if holders else "unknown"


@contextlib.contextmanager
def gate_slot(label, poll=5.0, timeout=None):
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    slots = _slots_from_env()
    effective_timeout = _timeout_from_env(timeout)
    deadline = time.monotonic() + effective_timeout
    announced = False
    while True:
        for i in range(slots):
            fd = os.open(lock_dir / f"slot{i}.lock", os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except BaseException:
                os.close(fd)
                raise
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()} {label}\n".encode())
                yield i
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            return
        holders = _active_holders(lock_dir, slots)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"no gate slot free after {effective_timeout}s ({label}); active holders: {holders}")
        if not announced:
            print(
                f"[gate-lock] {label}: waiting for a free slot (max {slots} concurrent gates; active: {holders})",
                file=sys.stderr,
            )
            announced = True
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
