"""One JSON line per real gate run, so gate slots and gate scripts can be tuned from data.

Recording never fails a gate: a write error is a stderr warning. The one exception is
`fail_on_skip` (Gate 2), where an output log that cannot be read fails closed.
"""
import contextlib
import json
import os
import queue
import re
import select
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib.main_sync import cached_main_ref
from lib.repo import RepoNotFoundError, find_repo_root

_SKIP_LINE = re.compile(rb"^\[gate-skip\] ", re.MULTILINE)
_ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
# A process the gate left running keeps the pipe open; do not wait on it for ever.
_DRAIN_SECS = 5.0


def log_path() -> Path:
    env = os.environ.get("PSRW_GATE_TIMES")
    return Path(env) if env else Path.home() / ".cache/psrw/gate-times.jsonl"


def _repo_name(tree: Path) -> str:
    try:
        return find_repo_root(tree).name
    except RepoNotFoundError:
        return Path(tree).name


def gate_log_path(tree: Path, gate: str) -> Path:
    start = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    # shortcut: logs are never pruned; add a TTL sweep when the directory gets large.
    return log_path().parent / "gate-logs" / f"{_repo_name(tree)}-{gate}-{start}.log"


def _incomplete_marker(log: Path) -> Path:
    return log.with_name(log.name + ".incomplete")


class _Capture:
    """What run_teed put into one log during one timed() run. The verdict reads this, never the file's existence."""
    __slots__ = ("commands", "complete", "written")

    def __init__(self) -> None:
        self.commands = 0  # run_teed calls that targeted the log
        self.complete = 0  # ... of which every byte the gate wrote was read and reached the log
        self.written = 0   # bytes appended to the log


_captures: dict[Path, _Capture] = {}  # log -> capture, only while its timed() runs


def _mark_incomplete(log: Path) -> None:
    """Best-effort trace for whoever reads the log later; the in-process _Capture is the authority."""
    try:
        _incomplete_marker(log).touch(mode=0o600)
    except OSError:
        pass


def _warn(message: str) -> None:
    """stderr, dropped rather than blocking when the terminal downstream is stalled."""
    try:
        sys.stderr.flush()
        if select.select([], [2], [], 1.0)[1]:
            os.write(2, (message[:500] + "\n").encode())
    except (OSError, ValueError):
        pass


def run_teed(cmd: list[str], *, cwd: Path, env: dict, log: Path) -> int:
    """subprocess.run(cmd).returncode, with stdout+stderr also appended to `log`.

    A stream that could not be read to its end leaves a marker beside the log, so it is never
    counted as skip-free.
    """
    cap = _captures.get(Path(log)) or _Capture()
    cap.commands += 1
    intact = True  # False for good once any byte of this command may be missing from the log
    sink = None
    try:
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        sink = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab", buffering=0)
    except OSError as e:
        print(f"⚠️  gate output not logged ({e})", file=sys.stderr)
        intact = False
        _mark_incomplete(log)
    lock = threading.RLock()
    pending = {1: b"", 2: b""}

    def record(data: bytes) -> None:
        nonlocal sink, intact
        with lock:
            if sink is None or sink.closed:
                intact = False
                return
            try:
                view = memoryview(data)
                while view:
                    done = sink.write(view)
                    cap.written += done
                    view = view[done:]
            except OSError as e:
                print(f"⚠️  gate output not logged ({e})", file=sys.stderr)
                intact = False
                sink, broken = None, sink
                _mark_incomplete(log)
                with contextlib.suppress(OSError):
                    broken.close()

    live: queue.Queue = queue.Queue()

    def forward() -> None:
        broken = set()
        while (item := live.get()) is not None:
            fd, chunk = item
            try:
                view = memoryview(chunk)
                while view and fd not in broken:
                    view = view[os.write(fd, view):]
            except OSError:
                broken.add(fd)

    # Reading never waits on the terminal, so a stalled one cannot keep lines out of the log.
    finished: set[int] = set()

    def pump(pipe, fd: int) -> None:
        try:
            while chunk := os.read(pipe.fileno(), 65536):
                live.put((fd, chunk))
                with lock:
                    head, sep, pending[fd] = (pending[fd] + chunk).rpartition(b"\n")
                    if sep:
                        record(head + sep)  # whole lines only, so the two streams cannot split one
            finished.add(fd)
        except Exception as e:
            _warn(f"⚠️  gate output read failed ({e})")
            pipe.close()  # the gate gets EPIPE instead of blocking on a pipe nobody reads

    sys.stdout.flush()
    sys.stderr.flush()
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env={**env, "PYTHONUNBUFFERED": "1"},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pumps = [threading.Thread(target=pump, args=(pipe, fd), daemon=True, name=f"psrw-gate-reader-{fd}")
                 for pipe, fd in ((proc.stdout, 1), (proc.stderr, 2))]
        printer = threading.Thread(target=forward, daemon=True)
        for t in (printer, *pumps):
            t.start()
        try:
            rc = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        deadline = time.monotonic() + _DRAIN_SECS
        for t in pumps:
            t.join(max(0.0, deadline - time.monotonic()))
        if finished != {1, 2}:
            _warn("⚠️  gate output is incomplete: a reader failed or a leftover process holds the pipe")
            with lock:
                intact = False
            _mark_incomplete(log)
        live.put(None)
        printer.join(_DRAIN_SECS)
        return rc
    finally:
        with lock:
            # Unterminated last lines, including those of a pipe a leftover process still holds.
            for tail in pending.values():
                if tail:
                    record(tail + b"\n")
            if sink is not None:
                sink.close()  # an error here propagates: the command is not counted complete
            if intact and finished == {1, 2}:
                cap.complete += 1


def head_sha(tree: Path) -> str | None:
    try:
        return _git(tree, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None


def changed_files(tree: Path, script: Path, *, env: dict, base: str | None = None) -> int | None:
    """Changed-path count from the gate script, else from git; None when neither can tell."""
    try:
        # Only ask a script that names the flag: others ignore it and run the whole gate.
        source = script.read_text(encoding="utf-8", errors="replace").splitlines()
        if any("--print-changed-paths" in line for line in source if not line.lstrip().startswith("#")):
            cp = subprocess.run([str(script), "--print-changed-paths"], cwd=tree, env=env,
                                capture_output=True, text=True, timeout=30)
            if cp.returncode == 0:
                return len([p for p in cp.stdout.splitlines() if p.strip()])
        base = base or cached_main_ref(tree)
        if base:
            return len(_git(tree, "diff", "--name-only", f"{base}...HEAD").splitlines())
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as e:
        print(f"⚠️  changed_files not recorded ({e})", file=sys.stderr)
    return None


def _count_skips(log: Path, cap: _Capture) -> int | None:
    """[gate-skip] lines in `log`; None unless every command teed into it was captured whole."""
    if cap.commands == 0 or cap.complete != cap.commands or _incomplete_marker(log).exists():
        return None
    try:
        data = log.read_bytes()
    except OSError as e:
        _warn(f"⚠️  cannot count [gate-skip] lines ({e})")
        return None
    if len(data) != cap.written:  # replaced, truncated or written by someone else since
        _warn(f"⚠️  gate log holds {len(data)} bytes, {cap.written} were written")
        return None
    text = _ANSI.sub(b"", data).replace(b"\r", b"\n")  # colour or progress bars
    return len(_SKIP_LINE.findall(text))


def timed(gate: str, tree: Path, run, *, feature: str | None = None, extra: dict | None = None,
          log_path: Path | None = None, fail_on_skip: bool = False) -> int:
    """Run `run()` (returns an exit code), append its timing line, return the code.

    With `log_path` (the file `run` tees into) the line also carries `skips` and `tier`;
    `fail_on_skip` turns any skip, or an unreadable log, into a non-zero code.
    """
    start = datetime.now(timezone.utc)
    t0 = time.monotonic()
    result = "error"
    info = dict(extra or {})
    if log_path is not None:
        full = os.environ.get("PRECHECK_FULL") == "1" or gate == "gate2"
        info.setdefault("tier", "full" if full else "scoped")
    cap = _Capture()
    if log_path is not None:
        _captures[Path(log_path)] = cap
    try:
        rc = run()
        if log_path is not None:
            skips = info["skips"] = _count_skips(log_path, cap)
            if fail_on_skip and skips != 0:
                why = "[gate-skip] lines could not be counted" if skips is None else \
                    f"{skips} [gate-skip] line(s) detected"
                _warn(f"[psrw] Gate {gate.removeprefix('gate')} failed: {why}")
                rc = rc or 1
        result = "pass" if rc == 0 else "fail"
        return rc
    finally:
        if log_path is not None:
            _captures.pop(Path(log_path), None)
        duration = round(time.monotonic() - t0, 1)
        _append(gate, tree, feature, start, duration, result, info)
        if gate == "gate1" and result != "error":
            _append_repo_timing(tree, start, duration, result == "pass")


def record_cache_hit(gate: str, tree: Path, *, feature: str | None = None) -> None:
    _append(gate, tree, feature, datetime.now(timezone.utc), 0.0, "cache_hit")


def record_slot_timeout(gate: str, tree: Path, *, feature: str | None, weight: str, wait_s: float) -> None:
    """A gate that gave up waiting for a slot. It never ran, so duration_s is 0.0."""
    _append(gate, tree, feature, datetime.now(timezone.utc), 0.0, "slot_timeout",
            {"weight": weight, "wait_s": wait_s})


def _append(gate: str, tree: Path, feature: str | None, start: datetime, duration: float, result: str,
            extra: dict | None = None) -> None:
    try:
        entry = {
            **(extra or {}),
            "repo": _repo_name(tree),
            "gate": gate,
            "feature": feature or Path(tree).name,
            "start": start.isoformat(timespec="seconds"),
            "duration_s": duration,
            "result": result,
        }
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print(f"⚠️  gate timing not recorded ({e})", file=sys.stderr)


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=tree, capture_output=True, text=True,
                          check=True, timeout=10).stdout.strip()


def _precheck_logged_total(path: Path, sha: str, branch: str, start: datetime, now: datetime) -> bool:
    """True when a repo precheck.sh already wrote this run's total row (start- or exit-stamped)."""
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 16384))
            tail = f.read().decode("utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return False
    start_utc = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start.astimezone(timezone.utc)
    window_lo = start_utc.replace(microsecond=0) - timedelta(seconds=10)
    window_hi = now + timedelta(seconds=10)
    for line in reversed(tail):
        try:
            row = json.loads(line)
            ts = datetime.fromisoformat(row["ts"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        row_branch = row.get("branch")
        branch_ok = row_branch == branch or (branch == "HEAD" and row_branch == "unknown")
        if (row.get("section") == "total" and row.get("source") != "psrw"
                and row.get("sha") == sha and branch_ok
                and window_lo <= ts <= window_hi):
            return True
    return False


def _append_repo_timing(tree: Path, start: datetime, secs: float, ok: bool) -> None:
    """Append the Gate 1 total to <main-checkout>/.claude/state/gate-timing.jsonl (per-repo dashboards)."""
    if os.environ.get("PSRW_GATE_TIMING_LOGGED") == "1":
        return
    try:
        common = Path(_git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        sha = _git(tree, "rev-parse", "HEAD")
        branch = _git(tree, "rev-parse", "--abbrev-ref", "HEAD")
        path = common.parent / ".claude/state/gate-timing.jsonl"
        now = datetime.now(timezone.utc).replace(microsecond=0)
        if _precheck_logged_total(path, sha, branch, start, now):
            return
        row = {"ts": now.isoformat().replace("+00:00", "Z"), "sha": sha, "branch": branch,
               "section": "total", "secs": secs, "ok": ok, "source": "psrw"}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception as e:  # recording must never alter or mask the gate result
        print(f"⚠️  gate-timing.jsonl not recorded ({e})", file=sys.stderr)


def last_runs(n: int) -> list[dict]:
    try:
        lines = log_path().read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    except OSError as e:
        print(f"⚠️  cannot read gate timing log ({e})", file=sys.stderr)
        return []
    runs = []
    for line in lines:
        try:
            run = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(run, dict) and isinstance(run.get("duration_s"), (int, float)):
            runs.append(run)
    return runs[-n:] if n > 0 else []
