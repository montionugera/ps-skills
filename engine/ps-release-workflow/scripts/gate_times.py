"""ps-release-workflow:gate-times — the last N Gate 1 / Gate 2 runs on this machine.

Usage:
    python3 gate_times.py [-n N]

Reads ~/.cache/psrw/gate-times.jsonl (or $PSRW_GATE_TIMES). Read-only; exits 0.
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import argparse

from lib.gate_times import last_runs, log_path


def main() -> int:
    ap = argparse.ArgumentParser(prog="psrw gate-times", description="Show the last N gate runs (repo, gate, feature, duration, result).")
    ap.add_argument("-n", type=int, default=20, help="how many runs to show (default 20)")
    args = ap.parse_args()
    runs = last_runs(args.n)
    if not runs:
        print(f"No gate runs recorded yet ({log_path()}).")
        return 0
    print(f"{'start':<25} {'repo':<18} {'gate':<6} {'secs':>7}  {'result':<9} feature")
    for r in runs:
        print(f"{r.get('start', '?'):<25} {str(r.get('repo', '?'))[:18]:<18} {r.get('gate', '?'):<6} "
              f"{r.get('duration_s', 0):>7}  {r.get('result', '?'):<9} {r.get('feature', '?')}")
    for gate in sorted({r.get("gate") for r in runs if r.get("gate")}):
        hits = sum(1 for r in runs if r.get("gate") == gate and r.get("result") == "cache_hit")
        timeouts = sum(1 for r in runs if r.get("gate") == gate and r.get("result") == "slot_timeout")
        secs = [float(r.get("duration_s", 0)) for r in runs
                if r.get("gate") == gate and r.get("result") not in ("cache_hit", "slot_timeout")]
        parts = [f"{len(secs)} run(s)"]
        if secs:
            parts += [f"mean {sum(secs) / len(secs):.1f}s", f"max {max(secs):.1f}s"]
        if hits:
            parts.append(f"{hits} cache hit(s)")
        if timeouts:
            parts.append(f"{timeouts} slot timeout(s)")
        print(f"{gate}: {', '.join(parts)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
