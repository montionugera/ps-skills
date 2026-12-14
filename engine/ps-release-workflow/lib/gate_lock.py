"""Machine-wide counting locks: N heavy gates and M light gates run at once, in separate pools.

The flock is the lock: the kernel drops it when the holder dies, so there is nothing
to reclaim. The JSON line in a slot file only describes the holder to waiters. It is
written in place through the locked descriptor; never replace or unlink a slot file,
a new inode would hand out the same slot twice.
"""
import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_DEFAULT_LOCK_DIR = Path.home() / ".cache/psrw/gate-locks"
LOCK_DIR = _DEFAULT_LOCK_DIR
SLOTS = 2
LIGHT_SLOTS = 2
TIMEOUTS = {"light": 600.0, "heavy": 3600.0}
MAX_TIMEOUT = 14400.0
PROGRESS_INTERVAL = 60.0
LIGHT_WARN_SECS = 300.0
HELD_ENV = "PSRW_GATE_HELD"
_held_here: list[str] = []
_held_guard = threading.Lock()
PRESSURE_LEVEL_CRITICAL = 4
MEMORY_FREE_MIN_PCT = 20
LOAD_PER_CPU_MAX = 2.0
TELEMETRY_TIMEOUT = 5
_announced = False


class GateNestingError(TimeoutError):
    """A request that can never be granted from inside the gate slot it runs in.

    A TimeoutError, so every caller that reports a slot timeout reports this the same way, without the wait.
    """


def _lock_dir() -> Path:
    if LOCK_DIR != _DEFAULT_LOCK_DIR:
        return Path(LOCK_DIR).expanduser().resolve()
    env_dir = os.environ.get("PSRW_GATE_LOCK_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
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
    try:
        load = os.getloadavg()[0]
    except OSError:
        load = None
    ncpu = os.cpu_count() or 1
    missing = [n for n, v in (("vm_pressure_level", level), ("memory_pressure", free),
                              ("loadavg", load)) if v is None]
    if missing:
        return True, "macOS telemetry unreadable (" + ", ".join(missing) + "), failing closed"
    summary = f"vm_pressure_level={level}, free={free}%, load={load:.1f}/{ncpu}"
    triggers = [t for t, hit in (
        (f"vm_pressure_level={level}", level >= PRESSURE_LEVEL_CRITICAL),
        (f"free={free}%", free < MEMORY_FREE_MIN_PCT),
        (f"load={load:.1f}/{ncpu}", load >= LOAD_PER_CPU_MAX * ncpu),
    ) if hit]
    if triggers:
        return True, "memory pressure: " + ", ".join(triggers) + f" ({summary})"
    return False, summary


def _linux_pressure():
    try:
        load = os.getloadavg()[0]
    except OSError:
        return False, "load unknown"
    ncpu = os.cpu_count() or 1
    summary = f"load={load:.1f}/{ncpu}"
    if load >= LOAD_PER_CPU_MAX * ncpu:
        return True, f"cpu load: {summary}"
    return False, summary


def _memory_pressured(_unused=None):
    """(is_pressured, reason). macOS reads pressure/free/load; Linux checks load. Swap never clamps slots."""
    if sys.platform == "darwin":
        return _darwin_pressure()
    return _linux_pressure()


def _auto_slots():
    if _simulator_booted():
        return 1, "an iOS simulator is booted"
    pressured, reason = _memory_pressured()
    return (1, reason) if pressured else (2, "no booted simulator, " + reason)


def _slots_from_env():
    global _announced
    if SLOTS != 2:
        return SLOTS
    raw = os.environ.get("PSRW_GATE_SLOTS", "").strip()
    clamped = False
    try:
        env_slots = max(1, int(raw))
        pressured, why = _memory_pressured() if env_slots >= 2 else (False, "")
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


def _light_slots() -> int:
    """Light-pool cap. 0 turns the pool off: light gates then queue in the heavy pool."""
    if LIGHT_SLOTS != 2:
        return LIGHT_SLOTS
    raw = os.environ.get("PSRW_GATE_LIGHT_SLOTS", "").strip()
    try:
        want = max(0, int(raw)) if raw else 2
    except ValueError:
        print(f"[gate-lock] invalid PSRW_GATE_LIGHT_SLOTS={raw!r}: light pool off, light gates use the heavy pool",
              file=sys.stderr)
        return 0
    return 1 if want > 1 and _auto_slots()[0] == 1 else want


def _pool(weight):
    """(weight, slot-file prefix, cap). With the light pool off, a light gate is heavy in every respect."""
    if weight == "light":
        cap = _light_slots()
        if cap > 0:
            return "light", "light", cap
    return "heavy", "slot", _slots_from_env()


def weight_for(tree) -> str:
    """Gate 1 weight from `gate_weight` in tree/.release.json: "light" only for that exact string, while the light pool is on."""
    try:
        data = json.loads((Path(tree) / ".release.json").read_text())
    except (OSError, ValueError):
        return "heavy"
    raw = data.get("gate_weight", "heavy") if isinstance(data, dict) else "heavy"
    if raw == "light":
        return "light" if _light_slots() > 0 else "heavy"
    if raw != "heavy":
        print(f"[gate-lock] ignored invalid gate_weight={raw!r} in {tree}/.release.json "
              f"(want \"light\" or \"heavy\"): using heavy", file=sys.stderr)
    return "heavy"


def _bounded(value, low: float, high: float):
    """value as a float within [low, high]; None when it is not a finite number."""
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return min(high, max(low, value)) if math.isfinite(value) else None


def _timeout_from_env(timeout=None, weight="heavy") -> float:
    """Wait limit in seconds, always finite and at most MAX_TIMEOUT: the wait loop ends on it."""
    name, raw, low = "timeout", timeout, 0.0
    if timeout is None:
        name, raw, low = "PSRW_GATE_LOCK_TIMEOUT", os.environ.get("PSRW_GATE_LOCK_TIMEOUT", "").strip(), 0.1
    if raw != "":
        value = _bounded(raw, low, MAX_TIMEOUT)
        if value is not None:
            return value
        print(f"[gate-lock] ignored invalid {name}={raw!r}: using {TIMEOUTS[weight]:.0f}s", file=sys.stderr)
    return TIMEOUTS[weight]


def _fmt_secs(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _describe(path: Path) -> str:
    try:
        txt = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    try:
        h = json.loads(txt)
        age = time.time() - datetime.fromisoformat(h["acquired_at"]).timestamp()
        return f"pid={h['pid']} {h['label']} running {_fmt_secs(age)}"
    except (ValueError, KeyError, TypeError):
        return txt  # "<pid> <label>" written by an engine that predates JSON holder records


def _flock_held(path: Path) -> bool:
    """True while a process holds an exclusive flock on the slot."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _active_holders(lock_dir: Path, prefix: str, cap: int) -> str:
    """Slots under the cap were just refused. One past it counts while held: a gate admitted before a clamp."""
    holders = []
    for path in sorted(lock_dir.glob(f"{prefix}*.lock")):
        index = re.fullmatch(rf"{prefix}([0-9]{{1,6}})", path.stem)
        if index and (int(index[1]) < cap or _flock_held(path)) and (d := _describe(path)):
            holders.append(f"{path.stem}: {d}")
    return ", ".join(holders) if holders else "unknown"


def _held_entries() -> list[tuple[str, int]]:
    """PSRW_GATE_HELD as (slot file, holder pid) pairs, outermost first. Malformed and repeated entries are dropped."""
    found = (re.fullmatch(r"((?:slot|light)[0-9]{1,6}\.lock):([0-9]{1,10})", entry)
             for entry in os.environ.get(HELD_ENV, "").split(","))
    return list(dict.fromkeys((m[1], int(m[2])) for m in found if m))


def _holder_pid(path: Path):
    """The pid in the record of a slot that is flock-held right now, else None."""
    if not _flock_held(path):
        return None
    try:
        return json.loads(path.read_text()).get("pid")
    except (OSError, ValueError, AttributeError):
        return None


def _outer_slots(lock_dir: Path) -> list[tuple[str, int]]:
    """Live gate slots of other processes that this process sits inside, outermost first.

    PSRW_GATE_HELD is inherited by anything a gate spawns, so it can outlive the gate.
    An entry counts only while that slot is flock-held and its record names the same pid.
    Every entry is judged on every call: taking or freeing a slot of our own never hides an outer one.
    Each slot file is probed once, however long the chain is.
    """
    live, holder_of = [], {}
    for name, pid in _held_entries():
        if pid == os.getpid():
            continue
        if name not in holder_of:
            holder_of[name] = _holder_pid(lock_dir / name)
        if holder_of[name] == pid:
            live.append((name, pid))
    return live


def refuse_inside_slot(verb: str) -> bool:
    """True, with an ERROR line, when this command was started anywhere inside a live gate slot.

    Every command that takes a repo lock calls this before it changes anything: another command
    can hold that lock while it waits for the slot this one sits in.
    """
    live = _outer_slots(_lock_dir())
    if live:
        print(f"ERROR: psrw {verb} cannot run inside gate slot {live[-1][0]} (PSRW_GATE_HELD): "
              f"run it outside psrw-gate-exec and outside gate scripts", file=sys.stderr)
    return bool(live)


def forbid_repo_lock_inside_slot() -> None:
    """Backstop inside file_lock, for a caller that did not ask refuse_inside_slot first."""
    live = _outer_slots(_lock_dir())
    if live:
        raise GateNestingError(f"a psrw repo lock cannot be taken inside gate slot {live[-1][0]} "
                               f"(held by pid {live[-1][1]}, PSRW_GATE_HELD)")


def _advertise(name: str, held: bool) -> None:
    """Keep PSRW_GATE_HELD listing every slot this process sits in: the inherited ones, then its own.

    The inherited entries are never dropped, so freeing our own slot hands the outer marker back unchanged.
    """
    with _held_guard:
        if held:
            _held_here.append(name)
        elif name in _held_here:
            _held_here.remove(name)
        me = os.getpid()
        chain = [entry for entry in _held_entries() if entry[1] != me] + [(own, me) for own in _held_here]
        if chain:
            os.environ[HELD_ENV] = ",".join(f"{slot}:{pid}" for slot, pid in chain)
        else:
            os.environ.pop(HELD_ENV, None)


@contextlib.contextmanager
def gate_slot(label, poll=5.0, timeout=None, weight="heavy", meta=None, on_timeout=None):
    lock_dir = _lock_dir()
    lock_dir.mkdir(parents=True, exist_ok=True)
    live = _outer_slots(lock_dir)
    of_parent = [name for name, pid in live if pid == os.getppid()]
    if len(of_parent) == 1:
        if weight != "light" and of_parent[0].startswith("light"):
            raise GateNestingError(f"heavy gate {label!r} cannot run inside light gate slot {of_parent[0]}: "
                                   f"a light slot never covers heavy work; run it outside the light gate")
        print(f"[gate-lock] {label}: already inside gate slot {of_parent[0]}, not taking another", file=sys.stderr)
        yield None
        return
    outer, holder = live[-1] if live else ("", 0)
    if outer:
        why = (f"its parent (pid {os.getppid()}) holds {len(of_parent)} slots and the one that covers it cannot be told"
               if of_parent else f"not a direct child of its holder (pid {holder})")
        print(f"[gate-lock] {label}: inside gate slot {outer}, but {why}: taking a slot of its own, "
              f"without waiting", file=sys.stderr)
    weight, prefix, cap = _pool(weight)
    poll = _bounded(poll, 0.01, 60.0) or 5.0
    effective_timeout = _timeout_from_env(timeout, weight)
    start = time.monotonic()
    deadline = start + effective_timeout
    next_note = start
    while True:
        for i in range(cap):
            name = f"{prefix}{i}.lock"
            fd = os.open(lock_dir / name, os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except BaseException:
                os.close(fd)
                raise
            advertised = False
            prev_lock_dir_env = None
            pinned_lock_dir_env = False
            try:
                record = {**(meta or {}), "pid": os.getpid(), "label": label, "weight": weight,
                          "acquired_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                payload = (json.dumps(record) + "\n").encode()
                os.ftruncate(fd, 0)
                written = os.write(fd, payload)
                if written != len(payload):
                    raise OSError(f"short write to gate lock {name} ({written}/{len(payload)} bytes)")
                prev_lock_dir_env = os.environ.get("PSRW_GATE_LOCK_DIR")
                if prev_lock_dir_env and not Path(prev_lock_dir_env).expanduser().is_absolute():
                    os.environ["PSRW_GATE_LOCK_DIR"] = str(lock_dir)
                    pinned_lock_dir_env = True
                _advertise(name, True)
                advertised = True
                if next_note != start:
                    print(f"[gate-lock] {label}: got {name} after {_fmt_secs(time.monotonic() - start)}",
                          file=sys.stderr)
                yield i
            finally:
                try:
                    if advertised:
                        _advertise(name, False)
                    if pinned_lock_dir_env and prev_lock_dir_env is not None:
                        with _held_guard:
                            if not _held_here:
                                os.environ["PSRW_GATE_LOCK_DIR"] = prev_lock_dir_env
                finally:
                    try:
                        os.ftruncate(fd, 0)
                    except OSError:
                        pass
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
            return
        if outer:
            # Waiting for one slot while sitting in another is how two gates deadlock.
            raise GateNestingError(f"no {weight} gate slot is free for {label!r}, and a command inside gate slot {outer} "
                                   f"(held by pid {holder}) never waits for another one; "
                                   f"held by: {_active_holders(lock_dir, prefix, cap)}")
        now = time.monotonic()
        if now >= deadline:
            holders = _active_holders(lock_dir, prefix, cap)
            if on_timeout:
                try:
                    on_timeout(round(now - start, 1))
                except Exception as e:
                    print(f"[gate-lock] {label}: on_timeout callback failed ({type(e).__name__}: {e})", file=sys.stderr)
            raise TimeoutError(
                f"no {weight} gate slot free after {_fmt_secs(effective_timeout)} ({label}); held by: {holders}")
        if now >= next_note:
            print(f"[gate-lock] {label}: waiting {_fmt_secs(now - start)}/{_fmt_secs(effective_timeout)} "
                  f"for a {weight} gate slot (max {cap}); held by: {_active_holders(lock_dir, prefix, cap)}",
                  file=sys.stderr)
            next_note = now + PROGRESS_INTERVAL
            weight, prefix, cap = _pool(weight)
        time.sleep(min(poll, max(0.0, deadline - now)))
