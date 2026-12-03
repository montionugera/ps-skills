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
PRESSURE_LEVEL_CRITICAL = 4
MEMORY_FREE_MIN_PCT = 20
SWAP_USED_MAX_MB = 16384
LOAD_PER_CPU_MAX = 2.0
TELEMETRY_TIMEOUT = 5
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
    """Linux only: fraction of swap in use, or None when there is no swap or it cannot be read."""
    try:
        info = dict(re.findall(r"^(Swap\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
        total = float(info["SwapTotal"])
        used = total - float(info["SwapFree"])
    except (OSError, KeyError, ValueError):
        return None
    return used / total if total > 0 else None


def _telemetry(name, fallback, *args):
    for exe in dict.fromkeys(filter(None, (shutil.which(name), fallback))):
        try:
            proc = subprocess.run([exe, *args], capture_output=True, text=True, timeout=TELEMETRY_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout
    return ""


def _darwin_pressure():
    level_out = _telemetry("sysctl", "/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    level = int(level_out) if level_out.isdigit() else None
    m = re.search(r"memory free percentage:\s*(\d+)%",
                  _telemetry("memory_pressure", "/usr/bin/memory_pressure", "-Q"), re.I)
    free = int(m[1]) if m else None
    m = re.search(r"used\s*=\s*([\d.]+)\s*([KMG])", _telemetry("sysctl", "/usr/sbin/sysctl", "-n", "vm.swapusage"))
    swap_mb = float(m[1]) * _UNIT_MB[m[2]] if m else None
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    ncpu = os.cpu_count() or 1
    missing = [n for n, v in (("vm_pressure_level", level), ("memory_pressure", free),
                              ("vm.swapusage", swap_mb), ("loadavg", load)) if v is None]
    if missing:
        return True, "macOS telemetry unreadable (" + ", ".join(missing) + "), failing closed"
    summary = f"vm_pressure_level={level}, free={free}%, swap={swap_mb:.0f}MB, load={load:.1f}/{ncpu}"
    triggers = [t for t, hit in (
        (f"vm_pressure_level={level}", level >= PRESSURE_LEVEL_CRITICAL),
        (f"free={free}%", free < MEMORY_FREE_MIN_PCT),
        (f"swap={swap_mb:.0f}MB", swap_mb >= SWAP_USED_MAX_MB),
        (f"load={load:.1f}/{ncpu}", load >= LOAD_PER_CPU_MAX * ncpu),
    ) if hit]
    if triggers:
        return True, "memory pressure: " + ", ".join(triggers) + f" ({summary})"
    return False, summary


def _memory_pressured(swap_limit):
    """(is_pressured, reason). macOS reads four live signals; Linux compares swap use to swap_limit."""
    if sys.platform == "darwin":
        return _darwin_pressure()
    swap = _swap_used_fraction()
    if swap is not None and swap > swap_limit:
        return True, f"swap {swap:.0%} used (> {swap_limit:.0%})"
    return False, "swap " + ("unknown" if swap is None else f"{swap:.0%} used")


def _auto_slots():
    if _simulator_booted():
        return 1, "an iOS simulator is booted"
    pressured, reason = _memory_pressured(SWAP_PRESSURE)
    return (1, reason) if pressured else (2, "no booted simulator, " + reason)


def _slots_from_env():
    global _announced
    if SLOTS != 2:
        return SLOTS
    raw = os.environ.get("PSRW_GATE_SLOTS", "").strip()
    clamped = False
    try:
        env_slots = max(1, int(raw))
        pressured, why = _memory_pressured(SWAP_CRITICAL) if env_slots >= 2 else (False, "")
        if pressured:
            slots = 1
            clamped = True
            reason = f"{why} (clamped from PSRW_GATE_SLOTS={env_slots})"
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
