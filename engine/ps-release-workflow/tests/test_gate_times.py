"""Gate timing log (lib/gate_times.py) and the `psrw gate-times` verb."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lib import gate_times

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gate_times.py"
FIELDS = {"repo", "gate", "feature", "start", "duration_s", "result"}


def _lines(home: Path) -> list[dict]:
    path = home / ".cache/psrw/gate-times.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_pass_and_fail_each_append_one_line(_isolate_home, tmp_repo):
    assert gate_times.timed("gate1", tmp_repo, lambda: 0) == 0
    assert gate_times.timed("gate2", tmp_repo, lambda: 3, feature="release/1.2") == 3
    first, second = _lines(_isolate_home)
    assert set(first) == FIELDS and set(second) == FIELDS
    assert (first["gate"], first["result"], first["feature"], first["repo"]) == \
        ("gate1", "pass", tmp_repo.name, tmp_repo.name)
    assert (second["gate"], second["result"], second["feature"]) == ("gate2", "fail", "release/1.2")
    assert isinstance(first["duration_s"], float) and first["start"].endswith("+00:00")


def test_a_raising_gate_records_error_and_reraises(_isolate_home, tmp_repo):
    def boom():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        gate_times.timed("gate1", tmp_repo, boom)
    assert _lines(_isolate_home)[0]["result"] == "error"


def test_unwritable_log_never_fails_the_gate(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("PSRW_GATE_TIMES", str(blocker / "sub" / "gate-times.jsonl"))
    assert gate_times.timed("gate1", tmp_path, lambda: 0) == 0
    assert "gate timing not recorded" in capsys.readouterr().err


def test_worktree_runs_are_attributed_to_the_main_repo(tmp_repo):
    wt = tmp_repo.parent / "wt"
    subprocess.run(["git", "worktree", "add", "-q", str(wt)], cwd=tmp_repo, check=True)
    gate_times.timed("gate1", wt, lambda: 0)
    run = gate_times.last_runs(1)[0]
    assert (run["repo"], run["feature"]) == (tmp_repo.name, "wt")


def test_last_runs_skips_corrupt_lines_and_keeps_order(tmp_path, monkeypatch):
    log = tmp_path / "t.jsonl"
    log.write_text('{"gate": "gate1", "n": 1, "duration_s": 1}\nnot json\n[]\n3\n{"gate": "x", "duration_s": null}\n'
                   '{"gate": "gate2", "n": 2, "duration_s": 2}\n{"gate": "gate1", "n": 3, "duration_s": 3.5}\n')
    monkeypatch.setenv("PSRW_GATE_TIMES", str(log))
    assert [r["n"] for r in gate_times.last_runs(2)] == [2, 3]
    assert gate_times.last_runs(0) == []


def test_precheck_run_is_recorded(_isolate_home, tmp_path):
    from scripts import ship_current_work_to_release as ship
    tree = tmp_path / "F-009-thing"
    (tree / "scripts").mkdir(parents=True)
    sh = tree / "scripts" / "precheck.sh"
    sh.write_text("#!/bin/sh\nexit 0\n")
    sh.chmod(0o755)
    assert ship._run_precheck(tree) == 0
    (run,) = _lines(_isolate_home)
    assert (run["gate"], run["feature"], run["result"]) == ("gate1", "F-009-thing", "pass")



def test_precheck_cache_hit_is_recorded_and_runs_get_sccache_env(_isolate_home, tmp_path, monkeypatch):
    from scripts import ship_current_work_to_release as ship
    tree = tmp_path / "F-010-thing"
    (tree / "scripts").mkdir(parents=True)
    sh = tree / "scripts" / "precheck.sh"
    sh.write_text('#!/bin/sh\n[ "$RUSTC_WRAPPER" = /fake/sccache ]\n')
    sh.chmod(0o755)
    monkeypatch.delenv("RUSTC_WRAPPER", raising=False)
    monkeypatch.setattr(ship, "apply_sccache_env", lambda env: {**env, "RUSTC_WRAPPER": "/fake/sccache"})
    assert ship._run_precheck(tree) == 0

    def hit(_tree, _precheck, _run, on_cache_hit=None):
        on_cache_hit()
        return 0
    monkeypatch.setattr(ship.gate_cache, "run_cached", hit)
    assert ship._run_precheck(tree, feature="F-010") == 0
    runs = _lines(_isolate_home)
    assert [(r["result"], r["feature"]) for r in runs] == [("pass", "F-010-thing"), ("cache_hit", "F-010")]
    assert runs[1]["duration_s"] == 0.0


def _cli(*args, env_log: Path):
    import os
    env = {**os.environ, "PSRW_GATE_TIMES": str(env_log)}
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env)


def test_cli_with_no_log_prints_a_friendly_line(tmp_path):
    cp = _cli(env_log=tmp_path / "missing.jsonl")
    assert cp.returncode == 0 and "No gate runs recorded yet" in cp.stdout


def test_cli_shows_last_n_and_per_gate_summary(tmp_path):
    log = tmp_path / "t.jsonl"
    rows = [{"repo": "r", "gate": "gate1", "feature": f"F-00{i}", "start": f"2026-11-30T00:0{i}:00+00:00",
             "duration_s": float(i * 10), "result": "pass"} for i in range(1, 8)]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = _cli("-n", "5", env_log=log).stdout
    assert "F-001" not in out and "F-002" not in out and "F-003" in out and "F-007" in out
    assert "gate1: 5 run(s), mean 50.0s, max 70.0s" in out


def test_repo_lookup_failure_never_masks_the_gate_result(monkeypatch, tmp_path, capsys):
    def denied(_):
        raise PermissionError("denied")
    monkeypatch.setattr(gate_times, "find_repo_root", denied)
    assert gate_times.timed("gate1", tmp_path, lambda: 4) == 4
    assert "gate timing not recorded" in capsys.readouterr().err


def test_unreadable_log_warns_instead_of_looking_empty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PSRW_GATE_TIMES", str(tmp_path))
    assert gate_times.last_runs(5) == []
    assert "cannot read gate timing log" in capsys.readouterr().err



def test_record_cache_hit_writes_a_zero_second_cache_hit_line(_isolate_home, tmp_repo):
    gate_times.record_cache_hit("gate1", tmp_repo, feature="F-001")
    (run,) = _lines(_isolate_home)
    assert set(run) == FIELDS
    assert (run["gate"], run["feature"], run["result"], run["duration_s"]) == ("gate1", "F-001", "cache_hit", 0.0)
    assert gate_times.last_runs(1) == [run]


def test_unwritable_log_never_fails_a_cache_hit(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("PSRW_GATE_TIMES", str(blocker / "sub" / "gate-times.jsonl"))
    gate_times.record_cache_hit("gate1", tmp_path)
    assert "gate timing not recorded" in capsys.readouterr().err


def test_cli_excludes_cache_hits_from_mean_and_max_and_counts_them(tmp_path):
    log = tmp_path / "t.jsonl"
    rows = [{"repo": "r", "gate": "gate1", "feature": "F", "start": "s", "duration_s": d, "result": res}
            for d, res in [(10.0, "pass"), (20.0, "pass"), (0.0, "cache_hit"), (0.0, "cache_hit")]]
    rows.append({"repo": "r", "gate": "gate2", "feature": "F", "start": "s", "duration_s": 0.0, "result": "cache_hit"})
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = _cli(env_log=log).stdout
    assert "gate1: 2 run(s), mean 15.0s, max 20.0s, 2 cache hit(s)" in out
    assert "gate2: 0 run(s), 1 cache hit(s)" in out
