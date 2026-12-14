"""One JSON line per real gate run, so gate slots and gate scripts can be tuned from data.

Recording never fails a gate: a write error is a stderr warning.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib.repo import RepoNotFoundError, find_repo_root


def log_path() -> Path:
    env = os.environ.get("PSRW_GATE_TIMES")
    return Path(env) if env else Path.home() / ".cache/psrw/gate-times.jsonl"


def _repo_name(tree: Path) -> str:
    try:
        return find_repo_root(tree).name
    except RepoNotFoundError:
        return Path(tree).name


def timed(gate: str, tree: Path, run, *, feature: str | None = None, extra: dict | None = None) -> int:
    """Run `run()` (returns an exit code), append its timing line, return the code."""
    start = datetime.now(timezone.utc)
    t0 = time.monotonic()
    result = "error"
    try:
        rc = run()
        result = "pass" if rc == 0 else "fail"
        return rc
    finally:
        duration = round(time.monotonic() - t0, 1)
        _append(gate, tree, feature, start, duration, result, extra)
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
