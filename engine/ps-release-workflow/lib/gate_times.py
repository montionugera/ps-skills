"""One JSON line per real gate run, so gate slots and gate scripts can be tuned from data.

Recording never fails a gate: a write error is a stderr warning.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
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


def timed(gate: str, tree: Path, run, *, feature: str | None = None) -> int:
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
        _append(gate, tree, feature, start, duration, result)


def record_cache_hit(gate: str, tree: Path, *, feature: str | None = None) -> None:
    _append(gate, tree, feature, datetime.now(timezone.utc), 0.0, "cache_hit")


def _append(gate: str, tree: Path, feature: str | None, start: datetime, duration: float, result: str) -> None:
    try:
        entry = {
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
