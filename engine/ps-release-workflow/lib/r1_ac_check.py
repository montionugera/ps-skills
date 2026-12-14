"""R1 acceptance check for AC-9 (heavy pool) and AC-8 (light pool). Read-only.

usage: r1_ac_check.py [--ac9 <landed>] [--ac8 <first-opt-in>]     ISO times, e.g. 2026-12-15T10:00+07:00
       r1_ac_check.py --self-test
Only the checks asked for are run, and only they decide the exit code.
Reads ~/.cache/psrw/gate-times.jsonl, or the file named by PSRW_GATE_TIMES.
Exit 0: every check asked for is PASS. Exit 1: at least one FAIL.
Exit 2: none failed, at least one INCONCLUSIVE. Exit 3: wrong arguments, nothing was checked.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHECKS = {"--ac9": ("AC-9 heavy", "heavy"), "--ac8": ("AC-8 light", "light")}
LIMIT = {"light": 600.0, "heavy": 3600.0}
RAN = ("pass", "fail", "error")   # the results the engine writes for a gate that got a slot
GATES = ("gate1", "gate2")        # the gates recorded by lib/gate_times.py
P90_MAX = {"light": 120.0, "heavy": 600.0}
LIGHT_RUN_MAX = 300.0
WINDOW = timedelta(days=7)


def when(text):
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.astimezone()


def p90(values):
    """Nearest rank: the smallest value with at least 90 % of the values at or below it."""
    values = sorted(values)
    return values[(9 * len(values) + 9) // 10 - 1]


def pool(row):
    """The row's pool, or None when it names no known one."""
    weight = row.get("weight")
    return weight if isinstance(weight, str) and weight in LIMIT else None


def valid_repo(row):
    """True when the row names a non-empty repository string."""
    repo = row.get("repo")
    return isinstance(repo, str) and bool(repo.strip())


def valid_gate(row):
    """True when the row names a gate recorded by the engine."""
    gate = row.get("gate")
    return isinstance(gate, str) and gate in GATES


def valid_num(value):
    """True when value is a finite non-negative number (and not a bool)."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and 0 <= value < float("inf")


def flaw(row):
    """Why a row written by the patched engine cannot be judged, else ''."""
    if not valid_repo(row):
        return f"repo {row.get('repo')!r}"
    if not valid_gate(row):
        return f"gate {row.get('gate')!r}"
    if row.get("result") not in (*RAN, "slot_timeout"):
        return f"result {row.get('result')!r}"
    for key in ("duration_s", "wait_s"):
        value = row.get(key)
        if not valid_num(value):
            return f"{key} {value!r}"
    return "" if pool(row) else f"weight {row.get('weight')!r}"


def verdict(weight, since, rows, now, unreadable=()):
    old, bad, good = 0, [f"line {n} is not a gate row" for n in unreadable], []
    for line, at, row in rows:
        if at < since or at > now or pool(row) not in (weight, None):
            continue   # outside [since, now] or belonging to the other pool
        if row.get("result") == "cache_hit":
            if not valid_repo(row):
                bad.append(f"line {line}: repo {row.get('repo')!r}")
            elif not valid_gate(row):
                bad.append(f"line {line}: gate {row.get('gate')!r}")
            elif not valid_num(row.get("duration_s")):
                bad.append(f"line {line}: duration_s {row.get('duration_s')!r}")
            continue
        if ("weight" not in row and "wait_s" not in row and row.get("result") in RAN
                and valid_repo(row) and valid_gate(row) and valid_num(row.get("duration_s"))):
            old += 1
        elif flaw(row):
            bad.append(f"line {line}: {flaw(row)}")
        else:
            good.append(row)
    runs = [r for r in good if r["result"] != "slot_timeout"]
    waits = [r["wait_s"] for r in good]
    timeouts = [r for r in good if r["result"] == "slot_timeout" and r["wait_s"] >= LIMIT[weight]]
    slow = [r for r in runs if weight == "light" and r["duration_s"] > LIGHT_RUN_MAX]
    facts = f"runs {len(runs)}, slot timeouts {len(good) - len(runs)}"
    if len(good) - len(runs) > len(timeouts):
        facts += f" ({len(good) - len(runs) - len(timeouts)} under the {LIMIT[weight]:.0f} s default limit, not a breach)"
    if waits:
        facts += f", wait p90 {p90(waits)} s, max {max(waits)} s"
    broken = []
    if bad:
        broken.append(f"{len(bad)} row(s) cannot be judged: " + "; ".join(bad[:5]))
    if timeouts:
        broken.append(f"{len(timeouts)} slot timeout(s) at or over the {LIMIT[weight]:.0f} s limit: "
                      + ", ".join(f"{r.get('start')} {r.get('repo')} {r.get('feature')}" for r in timeouts))
    if waits and p90(waits) > P90_MAX[weight]:
        broken.append(f"wait p90 over {P90_MAX[weight]} s")
    if slow:
        broken.append(f"{len(slow)} light run(s) over {LIGHT_RUN_MAX} s: "
                      + ", ".join(f"{r.get('repo')} {r.get('feature')} {r['duration_s']} s" for r in slow))
    if broken:
        return "FAIL", f"{facts}; " + "; ".join(broken)
    if old:
        return "INCONCLUSIVE", f"{facts}; {old} row(s) in the window were written without the patch: give the time it went live"
    if not runs:
        return "INCONCLUSIVE", f"{facts}; no {weight} gate ran"
    if now - since < WINDOW:
        return "INCONCLUSIVE", f"{facts}; the window is shorter than {WINDOW.days} days"
    return "PASS", facts


def load(path):
    """([(line number, start, row)], [line numbers that are not a JSON object with a start time])."""
    rows, unreadable = [], []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return rows, unreadable
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TypeError("not a JSON object")
            rows.append((number, when(row["start"]), row))
        except (ValueError, KeyError, TypeError, OverflowError):
            unreadable.append(number)
    return rows, unreadable


def self_test():
    assert p90([0, 599]) == 599 and p90([5]) == 5 and p90(range(1, 11)) == 9 and p90(range(1, 111)) == 99
    now = datetime(2027, 1, 10, tzinfo=timezone.utc)
    old, new = now - timedelta(days=8), now - timedelta(days=1)

    def row(weight="heavy", wait=1.0, result="pass", dur=50.0, start=old + timedelta(hours=1), **more):
        return {"repo": "r", "feature": "F-1", "gate": "gate1", "start": start.isoformat(), "duration_s": dur,
                "result": result, "weight": weight, "wait_s": wait, **more}

    def without(key, **fields):
        return {k: x for k, x in row(**fields).items() if k != key}

    def v(weight, rows, since=old, unreadable=()):
        return verdict(weight, since, [(n, when(r["start"]), r) for n, r in enumerate(rows, 1)], now, unreadable)[0]

    timeout = dict(result="slot_timeout", dur=0.0)
    pre_patch = without("weight", wait=None)
    del pre_patch["wait_s"]
    assert v("heavy", []) == "INCONCLUSIVE"
    assert v("light", [row()]) == "INCONCLUSIVE", "heavy rows say nothing about the light pool"
    assert v("heavy", [row(start=old - timedelta(days=1))]) == "INCONCLUSIVE", "rows before the window do not count"
    assert v("heavy", [row(start=now + timedelta(seconds=1))]) == "INCONCLUSIVE", "future rows do not count"
    assert v("heavy", [row(start=(now + timedelta(hours=2)).astimezone(timezone(timedelta(hours=7))))]) == "INCONCLUSIVE"
    assert v("heavy", [row(start=now)]) == "PASS", "a row at exact now is inside the window"
    assert v("heavy", [row(), row(wait=float("nan"), start=now + timedelta(days=1))]) == "PASS", \
        "future rows outside [since, now] are filtered out"
    assert v("heavy", [row()], since=new) == "INCONCLUSIVE", "one day is not seven"
    assert v("heavy", [row()]) == "PASS"
    assert v("heavy", [row(gate="gate2")]) == "PASS"
    assert v("heavy", [row(), pre_patch]) == "INCONCLUSIVE", "a pre-patch row in the window: the patch was not live"
    assert v("heavy", [row(), dict(pre_patch, start=(old - timedelta(days=1)).isoformat())]) == "PASS"
    assert v("heavy", [row(wait=0), row(wait=599)]) == "PASS" and v("heavy", [row(wait=0), row(wait=601)]) == "FAIL"
    assert v("light", [row("light", wait=0), row("light", wait=121)]) == "FAIL"
    ten, ten_light = [row()] * 10, [row("light")] * 10   # enough runs that one long wait is not the p90
    assert v("heavy", ten + [row(wait=3600.0, **timeout)]) == "FAIL", "a timeout at the limit"
    assert v("heavy", ten + [row(wait=7200.0, **timeout)]) == "FAIL", "a timeout over the limit"
    assert v("heavy", ten + [row(wait=3599.9, **timeout)]) == "PASS", "the full limit, not 99 % of it"
    assert v("light", ten_light + [row("light", wait=599.9, **timeout)]) == "PASS"
    assert v("light", ten_light + [row("light", wait=600.0, **timeout)]) == "FAIL"
    assert v("heavy", [row(wait=3600.0, start=new, **timeout)], since=new) == "FAIL", "a breach fails at once"
    assert v("light", [row("light", dur=301.0)]) == "FAIL" and v("light", [row("light", dur=300.0)]) == "PASS"
    assert v("light", [row("light", result="fail")]) == "PASS", "a failing gate is still a light run"
    assert v("heavy", [row(result="error")]) == "PASS", "a gate that crashed still got its slot"
    cache_hit = {"repo": "r", "feature": "F-1", "gate": "gate1", "start": row()["start"], "duration_s": 0.0, "result": "cache_hit"}
    assert v("heavy", [row(), cache_hit]) == "PASS", "a cache hit ran no gate: it is not a pre-patch row"
    assert v("heavy", [cache_hit]) == "INCONCLUSIVE", "cache hits alone are no evidence"
    nan, inf = float("nan"), float("inf")
    for broken in (row(wait=nan), row(wait=inf), row(wait=-1), row(wait="1"), row(wait=True), row(dur=nan),
                   without("wait_s"), without("duration_s"), without("result"), without("duration_s", **timeout),
                   without("wait_s", **timeout), without("weight", **timeout), row(wait=nan, **timeout),
                   row(weight="hevy"), row(weight=["heavy"]), without("weight"), row(result="whatever"),
                   row(result=["pass"]),
                   without("repo"), row(repo=""), row(repo="   "), row(repo=None), row(repo=123),
                   row(repo=True), row(repo=["r"]),
                   without("gate"), row(gate=""), row(gate="exec"), row(gate="gate3"), row(gate="GATE1"),
                   row(gate=None), row(gate=1), row(gate=["gate1"]),
                   {k: x for k, x in pre_patch.items() if k != "repo"},
                   dict(pre_patch, gate="exec"),
                   {k: x for k, x in pre_patch.items() if k != "duration_s"},
                   dict(pre_patch, duration_s=nan),
                   {k: x for k, x in cache_hit.items() if k != "repo"},
                   dict(cache_hit, gate="exec"),
                   dict(cache_hit, duration_s=nan)):
        assert v("heavy", [row(), broken]) == "FAIL", f"a row that cannot be judged never passes: {broken}"
    assert v("light", [row("light"), row(wait=nan)]) == "PASS", "a broken heavy row is the heavy check's business"
    assert v("light", [row("light"), without("weight", **timeout)]) == "FAIL", "a row of no known pool fails both"
    assert v("heavy", [row()], unreadable=[3]) == "FAIL", "a line that is not a gate row never passes"
    assert v("heavy", [row(wait=nan, start=old - timedelta(days=1)), row()]) == "PASS", "rows before the window are not read"
    assert v("heavy", [row(wait=10 ** 400)]) == "FAIL", "a huge number is a long wait, not a crash"
    print("self-test ok")


def main(argv):
    if argv == ["--self-test"]:
        self_test()
        return 0
    asked = dict(zip(argv[::2], argv[1::2]))
    try:
        if not asked or len(argv) != 2 * len(asked) or set(asked) - set(CHECKS):
            raise ValueError("arguments")
        since = {flag: when(text) for flag, text in asked.items()}
    except (ValueError, OverflowError):
        print(__doc__, file=sys.stderr)
        return 3
    path = Path(os.environ.get("PSRW_GATE_TIMES") or Path.home() / ".cache/psrw/gate-times.jsonl")
    try:
        rows, unreadable = load(path)
    except OSError as e:
        print(f"ERROR: cannot read {path}: {e}", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    future = sum(1 for _, at, _ in rows if at > now)
    suffix = f", {future} future row(s) skipped" if future else ""
    print(f"{path}: {len(rows)} rows, {len(unreadable)} unreadable lines{suffix}")
    outcomes = set()
    for flag, (name, weight) in CHECKS.items():
        if flag in since:
            outcome, detail = verdict(weight, since[flag], rows, now, unreadable)
            outcomes.add(outcome)
            print(f"{name}: {outcome}: {detail}")
        else:
            print(f"{name}: not asked for")
    return 1 if "FAIL" in outcomes else 2 if "INCONCLUSIVE" in outcomes else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
