"""Unit tests for the R1 AC-8/AC-9 gate-times verification helper (lib/r1_ac_check.py)."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import r1_ac_check

SCRIPT = Path(__file__).resolve().parent.parent / "lib" / "r1_ac_check.py"


def _row(
    start: datetime,
    *,
    weight: str = "heavy",
    wait_s: float = 1.0,
    result: str = "pass",
    duration_s: float = 20.0,
    repo: object = "ps-skills",
    gate: object = "gate1",
) -> dict:
    return {
        "repo": repo,
        "feature": "F-001",
        "gate": gate,
        "start": start.isoformat(),
        "duration_s": duration_s,
        "result": result,
        "weight": weight,
        "wait_s": wait_s,
    }


def _verdict(weight: str, since: datetime, now: datetime, rows: list[dict], unreadable=()):
    parsed = [(i, r1_ac_check.when(r["start"]), r) for i, r in enumerate(rows, 1)]
    return r1_ac_check.verdict(weight, since, parsed, now, unreadable)


def test_self_test_passes_and_cli_self_test_exits_0():
    r1_ac_check.self_test()
    proc = subprocess.run([sys.executable, str(SCRIPT), "--self-test"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "self-test ok"


def test_future_timestamp_rows_are_filtered_out():
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    valid = _row(since + timedelta(hours=1))
    future_1s = _row(now + timedelta(seconds=1))
    future_1d_broken = _row(now + timedelta(days=1), wait_s=float("nan"))
    future_tz = _row((now + timedelta(hours=2)).astimezone(timezone(timedelta(hours=7))))
    at_now = _row(now)

    assert _verdict("heavy", since, now, [future_1s])[0] == "INCONCLUSIVE"
    assert _verdict("heavy", since, now, [future_tz])[0] == "INCONCLUSIVE"
    assert _verdict("heavy", since, now, [at_now])[0] == "PASS"
    outcome, detail = _verdict("heavy", since, now, [valid, future_1s, future_1d_broken, future_tz])
    assert outcome == "PASS"
    assert detail.startswith("runs 1,")


@pytest.mark.parametrize("bad_repo", [None, "", "   ", 123, True, ["ps-skills"]])
def test_invalid_repo_fails_verdict(bad_repo):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    bad = _row(since + timedelta(hours=1), repo=bad_repo)
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), bad])
    assert outcome == "FAIL"
    assert "repo" in detail


def test_missing_repo_fails_verdict():
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    missing = _row(since + timedelta(hours=1))
    del missing["repo"]
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), missing])
    assert outcome == "FAIL"
    assert "repo" in detail


@pytest.mark.parametrize("bad_gate", [None, "", "exec", "gate3", "GATE1", 1, ["gate1"]])
def test_invalid_gate_fails_verdict(bad_gate):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    bad = _row(since + timedelta(hours=1), gate=bad_gate)
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), bad])
    assert outcome == "FAIL"
    assert "gate" in detail


def test_missing_gate_fails_and_gate1_gate2_pass():
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    assert _verdict("heavy", since, now, [_row(since + timedelta(hours=1), gate="gate1")])[0] == "PASS"
    assert _verdict("heavy", since, now, [_row(since + timedelta(hours=1), gate="gate2")])[0] == "PASS"
    missing = _row(since + timedelta(hours=1))
    del missing["gate"]
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), missing])
    assert outcome == "FAIL"
    assert "gate" in detail


def test_pre_patch_row_requires_valid_repo_and_gate():
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    pre_patch_valid = {
        "repo": "ps-skills",
        "feature": "F-001",
        "gate": "gate1",
        "start": (since + timedelta(hours=1)).isoformat(),
        "duration_s": 12.0,
        "result": "pass",
    }
    assert _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), pre_patch_valid])[0] == "INCONCLUSIVE"

    no_repo = {k: v for k, v in pre_patch_valid.items() if k != "repo"}
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), no_repo])
    assert outcome == "FAIL" and "repo" in detail

    bad_gate = {**pre_patch_valid, "gate": "exec"}
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), bad_gate])
    assert outcome == "FAIL" and "gate" in detail

    bad_dur = {**pre_patch_valid, "duration_s": float("nan")}
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), bad_dur])
    assert outcome == "FAIL" and "duration_s" in detail

    no_dur = {k: v for k, v in pre_patch_valid.items() if k != "duration_s"}
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), no_dur])
    assert outcome == "FAIL" and "duration_s" in detail


@pytest.mark.parametrize("field,bad_val", [
    ("repo", ""),
    ("repo", None),
    ("gate", "exec"),
    ("gate", None),
    ("duration_s", float("nan")),
    ("duration_s", -1),
])
def test_corrupt_cache_hit_fails_verdict(field, bad_val):
    now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
    since = now - timedelta(days=8)
    hit = {
        "repo": "ps-skills",
        "feature": "F-001",
        "gate": "gate1",
        "start": (since + timedelta(hours=1)).isoformat(),
        "duration_s": 0.0,
        "result": "cache_hit",
        field: bad_val,
    }
    outcome, detail = _verdict("heavy", since, now, [_row(since + timedelta(hours=2)), hit])
    assert outcome == "FAIL"
    assert field in detail


def test_load_rejects_non_dict_json_objects(tmp_path):
    log = tmp_path / "gate-times.jsonl"
    now = datetime.now(timezone.utc)
    good = _row(now - timedelta(hours=1))
    log.write_text("\n".join([json.dumps(good), "[1, 2, 3]", '"just a string"', "123", "null"]) + "\n")
    rows, unreadable = r1_ac_check.load(log)
    assert len(rows) == 1
    assert unreadable == [2, 3, 4, 5]


def test_extreme_naive_date_overflow_is_handled(tmp_path):
    log = tmp_path / "gate-times.jsonl"
    extreme = {
        "repo": "ps-skills",
        "feature": "F-001",
        "gate": "gate1",
        "start": "0001-01-01T00:00:00",
        "duration_s": 1.0,
        "result": "pass",
        "weight": "heavy",
        "wait_s": 0.0,
    }
    log.write_text(json.dumps(extreme) + "\n")
    env = {"PATH": "/usr/bin:/bin", "TZ": "Asia/Bangkok", "PSRW_GATE_TIMES": str(log)}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--ac9", "2026-12-01T00:00:00+00:00"],
        env=env, capture_output=True, text=True,
    )
    assert proc.returncode == 1
    assert "1 unreadable lines" in proc.stdout
    assert "Traceback" not in proc.stderr

    arg_proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--ac9", "0001-01-01T00:00:00"],
        env=env, capture_output=True, text=True,
    )
    assert arg_proc.returncode == 3
    assert "Traceback" not in arg_proc.stderr


def test_cli_exit_codes_and_env_override(tmp_path, monkeypatch, capsys):
    log = tmp_path / "gate-times.jsonl"
    monkeypatch.setenv("PSRW_GATE_TIMES", str(log))
    now = datetime.now(timezone.utc)
    since_8d = (now - timedelta(days=8)).isoformat()
    since_1d = (now - timedelta(days=1)).isoformat()

    assert r1_ac_check.main(["--ac9", since_8d]) == 2
    capsys.readouterr()

    heavy_ok = _row(now - timedelta(days=7), weight="heavy", wait_s=5.0)
    future_bad = _row(now + timedelta(days=1), weight="heavy", wait_s=9999.0)
    log.write_text(json.dumps(heavy_ok) + "\n" + json.dumps(future_bad) + "\n")

    assert r1_ac_check.main(["--ac9", since_8d]) == 0
    out = capsys.readouterr().out
    assert "AC-9 heavy: PASS: runs 1," in out
    assert "1 future row(s) skipped" in out

    assert r1_ac_check.main(["--ac9", since_8d, "--ac8", since_8d]) == 2
    assert "AC-8 light: INCONCLUSIVE" in capsys.readouterr().out

    assert r1_ac_check.main(["--ac9", since_1d]) == 2
    capsys.readouterr()

    bad_repo_row = _row(now - timedelta(days=7), weight="heavy", repo="")
    log.write_text(json.dumps(heavy_ok) + "\n" + json.dumps(bad_repo_row) + "\n")
    assert r1_ac_check.main(["--ac9", since_8d]) == 1
    assert "AC-9 heavy: FAIL" in capsys.readouterr().out

    monkeypatch.setenv("PSRW_GATE_TIMES", str(tmp_path))
    assert r1_ac_check.main(["--ac9", since_8d]) == 1
    assert "ERROR: cannot read" in capsys.readouterr().err

    assert r1_ac_check.main(["--bogus"]) == 3
    capsys.readouterr()
