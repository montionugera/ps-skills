"""Gate timing log (lib/gate_times.py) and the `psrw gate-times` verb."""
import contextlib
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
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


def test_record_slot_timeout_writes_a_zero_second_row_with_weight_and_wait(_isolate_home, tmp_repo):
    gate_times.record_slot_timeout("gate1", tmp_repo, feature="F-001", weight="heavy", wait_s=12.5)
    (run,) = _lines(_isolate_home)
    assert set(run) == FIELDS | {"weight", "wait_s"}
    assert (run["result"], run["duration_s"], run["weight"], run["wait_s"]) == ("slot_timeout", 0.0, "heavy", 12.5)


def test_cli_counts_slot_timeouts_apart_from_runs(tmp_path):
    log = tmp_path / "t.jsonl"
    rows = [{"repo": "r", "gate": "gate1", "feature": "F", "start": "s", "duration_s": d, "result": res}
            for d, res in [(10.0, "pass"), (0.0, "slot_timeout")]]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert "gate1: 1 run(s), mean 10.0s, max 10.0s, 1 slot timeout(s)" in _cli(env_log=log).stdout


def _repo_rows(repo: Path) -> list[dict]:
    path = repo / ".claude/state/gate-timing.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()


def test_gate1_pass_and_fail_append_repo_timing_rows(tmp_repo, monkeypatch):
    assert gate_times.timed("gate1", tmp_repo, lambda: 0) == 0
    assert gate_times.timed("gate1", tmp_repo, lambda: 4) == 4
    ok_row, fail_row = _repo_rows(tmp_repo)
    assert set(ok_row) == {"ts", "sha", "branch", "section", "secs", "ok", "source"}
    assert (ok_row["sha"], ok_row["branch"], ok_row["section"], ok_row["source"]) == \
        (_head(tmp_repo), "main", "total", "psrw")
    assert ok_row["ok"] is True and fail_row["ok"] is False
    assert ok_row["ts"].endswith("Z") and ok_row["secs"] >= 0


def test_gate2_and_cache_hits_write_no_repo_timing_row(tmp_repo):
    gate_times.timed("gate2", tmp_repo, lambda: 0)
    gate_times.record_cache_hit("gate1", tmp_repo)
    assert _repo_rows(tmp_repo) == []


def test_worktree_gate1_row_lands_in_the_main_checkout(tmp_repo):
    wt = tmp_repo.parent / "wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(wt)], cwd=tmp_repo, check=True)
    gate_times.timed("gate1", wt, lambda: 0)
    assert not (wt / ".claude/state/gate-timing.jsonl").exists()
    assert _repo_rows(tmp_repo)[0]["branch"] == "feat"


def test_precheck_total_within_10s_is_not_double_logged(tmp_repo):
    state = tmp_repo / ".claude/state"
    state.mkdir(parents=True)
    now = gate_times.datetime.now(gate_times.timezone.utc).isoformat()
    own = {"ts": now, "sha": _head(tmp_repo), "branch": "main", "section": "total", "secs": 9, "ok": True}
    (state / "gate-timing.jsonl").write_text(json.dumps(own) + "\nnot json\n")
    gate_times.timed("gate1", tmp_repo, lambda: 0)
    assert len(_repo_rows_lenient(tmp_repo)) == 1


def test_stale_or_other_branch_precheck_total_still_logs(tmp_repo):
    state = tmp_repo / ".claude/state"
    state.mkdir(parents=True)
    sha = _head(tmp_repo)
    rows = [{"ts": "2020-01-01T00:00:00Z", "sha": sha, "branch": "main", "section": "total"},
            {"ts": gate_times.datetime.now(gate_times.timezone.utc).isoformat(), "sha": sha,
             "branch": "other", "section": "total"}]
    (state / "gate-timing.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    gate_times.timed("gate1", tmp_repo, lambda: 0)
    assert _repo_rows(tmp_repo)[-1]["source"] == "psrw"


def test_logged_env_guard_skips_the_repo_row(tmp_repo, monkeypatch):
    monkeypatch.setenv("PSRW_GATE_TIMING_LOGGED", "1")
    gate_times.timed("gate1", tmp_repo, lambda: 0)
    assert _repo_rows(tmp_repo) == []


def test_unwritable_repo_timing_never_changes_the_gate_result(tmp_repo, capsys):
    (tmp_repo / ".claude").mkdir()
    (tmp_repo / ".claude/state").write_text("a file, not a dir")
    assert gate_times.timed("gate1", tmp_repo, lambda: 0) == 0
    assert gate_times.timed("gate1", tmp_repo, lambda: 2) == 2
    assert "gate-timing.jsonl not recorded" in capsys.readouterr().err


def test_non_git_tree_never_changes_the_gate_result(tmp_path, capsys):
    assert gate_times.timed("gate1", tmp_path, lambda: 1) == 1
    assert "gate-timing.jsonl not recorded" in capsys.readouterr().err


def _repo_rows_lenient(repo: Path) -> list[dict]:
    rows = []
    for line in (repo / ".claude/state/gate-timing.jsonl").read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return rows


def test_naive_and_offset_precheck_timestamps_dedup_without_raising(tmp_repo):
    state = tmp_repo / ".claude/state"
    state.mkdir(parents=True)
    now = gate_times.datetime.now(gate_times.timezone.utc)
    naive = {"ts": now.replace(tzinfo=None).isoformat(), "sha": _head(tmp_repo), "branch": "main", "section": "total"}
    (state / "gate-timing.jsonl").write_text(json.dumps(naive) + "\n" + json.dumps({"ts": 5, "section": "total"}) + "\n")
    assert gate_times.timed("gate1", tmp_repo, lambda: 3) == 3
    assert len(_repo_rows(tmp_repo)) == 2
    bangkok = gate_times.timezone(dt.timedelta(hours=7))
    offset = dict(naive, ts=gate_times.datetime.now(bangkok).isoformat(), branch="main")
    (state / "gate-timing.jsonl").write_text(json.dumps(offset) + "\n")
    gate_times.timed("gate1", tmp_repo, lambda: 0)
    assert len(_repo_rows(tmp_repo)) == 1


def test_a_raising_gate_writes_no_repo_timing_row(tmp_repo):
    def boom():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        gate_times.timed("gate1", tmp_repo, boom)
    assert _repo_rows(tmp_repo) == []


def test_start_stamped_long_precheck_total_is_not_double_logged(tmp_repo, monkeypatch):
    t0 = dt.datetime(2026, 12, 8, 5, 0, 0, tzinfo=dt.timezone.utc)
    t_end = t0 + dt.timedelta(seconds=120)
    ticks = iter([t0, t_end])

    class _FakeDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return next(ticks)

    monkeypatch.setattr(gate_times, "datetime", _FakeDateTime)
    state = tmp_repo / ".claude/state"
    state.mkdir(parents=True)
    sha = _head(tmp_repo)

    def run_precheck():
        row = {"ts": t0.isoformat().replace("+00:00", "Z"), "sha": sha,
               "branch": "main", "section": "total", "secs": 120}
        (state / "gate-timing.jsonl").write_text(json.dumps(row) + "\n")
        return 0

    assert gate_times.timed("gate1", tmp_repo, run_precheck) == 0
    rows = _repo_rows(tmp_repo)
    assert len(rows) == 1 and rows[0]["secs"] == 120 and "source" not in rows[0]

    # An earlier precheck total (>10s before start) must NOT suppress a new psrw run
    ticks = iter([t0, t_end])
    earlier = {"ts": (t0 - dt.timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
               "sha": sha, "branch": "main", "section": "total", "secs": 120}
    (state / "gate-timing.jsonl").write_text(json.dumps(earlier) + "\n")
    assert gate_times.timed("gate1", tmp_repo, lambda: 0) == 0
    rows = _repo_rows(tmp_repo)
    assert len(rows) == 2 and rows[-1]["source"] == "psrw"


def test_detached_head_precheck_unknown_branch_dedups(tmp_repo):
    subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"], cwd=tmp_repo, check=True)
    state = tmp_repo / ".claude/state"
    state.mkdir(parents=True)
    now = gate_times.datetime.now(gate_times.timezone.utc).replace(microsecond=0)
    row = {"ts": now.isoformat().replace("+00:00", "Z"), "sha": _head(tmp_repo),
           "branch": "unknown", "section": "total", "secs": 45}
    (state / "gate-timing.jsonl").write_text(json.dumps(row) + "\n")
    assert gate_times.timed("gate1", tmp_repo, lambda: 0) == 0
    assert len(_repo_rows(tmp_repo)) == 1


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


TWO_SKIPS = "echo '[gate-skip] godot no-binary'; printf '[gate-skip] browser no-env' >&2"


def test_gate1_records_skips_changed_files_tier_and_still_passes(_isolate_home, tmp_repo, capfd, monkeypatch):
    from scripts import ship_current_work_to_release as ship
    monkeypatch.delenv("PRECHECK_FULL", raising=False)
    _script(tmp_repo / "scripts" / "precheck.sh",
            f'[ "$1" = --print-changed-paths ] && {{ printf "a\\nb\\nc\\n"; exit 0; }}\n{TWO_SKIPS}')
    assert ship._run_precheck(tmp_repo) == 0
    (run,) = _lines(_isolate_home)
    assert (run["result"], run["skips"], run["changed_files"], run["tier"]) == ("pass", 2, 3, "scoped")
    out, err = capfd.readouterr()
    assert "[gate-skip] godot" in out and "[gate-skip] browser" in err
    (log,) = (_isolate_home / ".cache/psrw/gate-logs").glob(f"{tmp_repo.name}-gate1-*.log")
    assert "[gate-skip] godot" in log.read_text() and "[gate-skip] browser" in log.read_text()


@pytest.mark.parametrize("body,rc,result", [(TWO_SKIPS, 1, "fail"), (f"{TWO_SKIPS}; exit 7", 7, "fail"),
                                            ("echo ' [gate-skip] indented'", 0, "pass")])
def test_gate2_fails_on_any_skip_and_keeps_a_failing_code(_isolate_home, tmp_path, capfd, body, rc, result):
    sh = _script(tmp_path / "integration.sh", body)
    log = gate_times.gate_log_path(tmp_path, "gate2")
    run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
    assert gate_times.timed("gate2", tmp_path, run, log_path=log, fail_on_skip=True) == rc
    (row,) = _lines(_isolate_home)
    assert (row["result"], row["tier"], row["skips"]) == (result, "full", 0 if rc == 0 else 2)
    assert ("Gate 2 failed: 2 [gate-skip] line(s) detected" in capfd.readouterr().err) == bool(rc)


def test_gate2_fails_closed_when_the_log_cannot_be_read(tmp_path):
    assert gate_times.timed("gate2", tmp_path, lambda: 0, log_path=tmp_path / "gone", fail_on_skip=True) == 1


def test_a_background_child_holding_the_pipe_does_not_hang_the_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_times, "_DRAIN_SECS", 0.2)
    sh = _script(tmp_path / "g.sh", "sleep 3 &\nexit 4")
    began = time.monotonic()
    assert gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=tmp_path / "l") == 4
    assert time.monotonic() - began < 2


def _nightly_repo(tmp_path, monkeypatch, *, precheck="exit 0", integ="exit 0", scoped_pass=True):
    repo = tmp_path / "atlas-map-forge"
    tree = repo / ".claude/worktrees/_release"
    monkeypatch.setattr(gate_times, "_repo_name", lambda _tree: "atlas-map-forge")
    _script(tree / "scripts" / "precheck.sh", precheck)
    _script(tree / "scripts" / "integration.sh", integ)
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=tree,
                                    check=True, capture_output=True, text=True).stdout.strip()
    (tree / ".gitignore").write_text(".claude/state/\n")  # as in the real repos; Gate 1 writes there
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "code")
    if scoped_pass:
        gate_times.timed("gate1", tree, lambda: 0, extra={"sha": git("rev-parse", "HEAD"), "tier": "scoped"})
        (tree / ".release.json").write_text("{}")  # ship's bookkeeping commit after the gate
        git("add", "-A")
        git("commit", "-qm", "bookkeeping")
    db = tmp_path / "agent.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE incidents (alert_key TEXT UNIQUE, source, service, severity, title, summary,"
                     " owner_agent, status, recurrence_count, created_at, updated_at)")
    return repo, tree, db


def _nightly_outcome(home: Path, db: Path):
    row = [r for r in _lines(home) if r["gate"] == "nightly"][-1]
    with sqlite3.connect(db) as conn:
        return row, conn.execute("SELECT source, service FROM incidents").fetchall()


HOLE = [("nightly-selector-hole", "atlas-map-forge")]


@pytest.mark.parametrize("scoped_pass,incidents", [(True, HOLE), (False, [])])
def test_nightly_logs_and_records_a_selector_hole(_isolate_home, tmp_path, monkeypatch, scoped_pass, incidents):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, scoped_pass=scoped_pass,
                                precheck='[ "$PRECHECK_FULL" = 1 ] && [ "$1" = --no-install ] && exit 1\nexit 0')
    assert nightly.run_repo(repo, db) is False
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["tier"], rows) == ("fail", "full", incidents)


def test_nightly_fails_on_a_skip_and_records_the_hole(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, integ="echo '[gate-skip] browser no-env'")
    assert nightly.run_repo(repo, db) is False
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], row["skips"], rows) == ("fail", 1, HOLE)


def test_nightly_slot_timeout_leaves_one_error_row_per_repo(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    for name in nightly.REPOS:
        (tmp_path / name / ".claude/worktrees/_release").mkdir(parents=True)

    def busy(*a, **k):
        raise TimeoutError("no gate slot")

    monkeypatch.setattr(nightly, "gate_slot", busy)
    assert nightly.main(["--repos-root", str(tmp_path)]) == 1
    rows = _lines(_isolate_home)
    assert [(r["gate"], r["result"]) for r in rows] == [("nightly", "error")] * 3
    assert all("no gate slot" in r["error"] for r in rows)


def test_nightly_takes_the_release_lock_before_the_slot(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch, scoped_pass=False)
    events = []

    def spy(name, real):
        @contextlib.contextmanager
        def wrapped(*a, **k):
            events.append((name, a[0]))
            with real(*a, **k):
                yield
        return wrapped

    monkeypatch.setattr(nightly, "file_lock", spy("lock", nightly.file_lock))
    monkeypatch.setattr(nightly, "gate_slot", spy("slot", nightly.gate_slot))
    assert nightly.run_repo(repo, db) is True
    assert [e[0] for e in events] == ["lock", "slot"] and events[0][1] == tree


def test_a_held_release_lock_times_out_into_an_error_row(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch, scoped_pass=False)
    monkeypatch.setattr(nightly, "LOCK_WAIT_SECS", 0.1)
    with nightly.file_lock(tree), pytest.raises(TimeoutError):
        nightly.run_repo(repo, db)
    assert _lines(_isolate_home)[-1]["result"] == "error"


@pytest.mark.parametrize("integ", [
    "git -c user.email=t@t -c user.name=t commit -q --allow-empty -m moved",
    "echo '# edited' >> precheck-note; touch stray.txt"])
def test_nightly_never_passes_a_moved_or_dirtied_release(_isolate_home, tmp_path, monkeypatch, integ):
    from scripts import atlas_nightly_runner as nightly
    repo, _, db = _nightly_repo(tmp_path, monkeypatch, integ=integ)
    assert nightly.run_repo(repo, db) is False
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], rows) == ("fail", [])  # no trustworthy SHA to blame


def test_nightly_does_not_run_gates_on_a_dirty_release(_isolate_home, tmp_path, monkeypatch):
    from scripts import atlas_nightly_runner as nightly
    repo, tree, db = _nightly_repo(tmp_path, monkeypatch, precheck="touch ran")
    (tree / "uncommitted.py").write_text("")
    assert nightly.run_repo(repo, db) is False
    row, rows = _nightly_outcome(_isolate_home, db)
    assert (row["result"], rows, (tree / "ran").exists()) == ("fail", [], False)


def test_nightly_dry_run_writes_nothing(_isolate_home, tmp_path, capsys):
    from scripts import atlas_nightly_runner as nightly
    assert nightly.main(["--dry-run", "--repos-root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.count("no _release worktree") == 3
    assert not (_isolate_home / ".cache/psrw").exists()


@pytest.mark.parametrize("body", ["sleep 3 &\nprintf '[gate-skip] last line, no newline'",
                                  "printf '\\033[33m[gate-skip] coloured\\033[0m\\n'",
                                  "printf 'building 99%%\\r[gate-skip] after progress\\n'"])
def test_gate2_still_sees_an_awkward_skip_line(tmp_path, monkeypatch, body):
    monkeypatch.setattr(gate_times, "_DRAIN_SECS", 0.2)
    sh = _script(tmp_path / "integration.sh", body)
    log = tmp_path / "out.log"
    run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
    assert gate_times.timed("gate2", tmp_path, run, log_path=log, fail_on_skip=True) == 1


def test_a_stalled_terminal_does_not_hide_a_skip_line(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_times, "_DRAIN_SECS", 0.2)
    sh = _script(tmp_path / "integration.sh",
                 "head -c 300000 /dev/zero | tr '\\0' x\necho\necho '[gate-skip] last'")
    log = tmp_path / "out.log"
    read_end, write_end = os.pipe()
    saved = os.dup(1)

    def slow_reader():
        time.sleep(1)
        while os.read(read_end, 65536):
            pass

    reader = threading.Thread(target=slow_reader)
    try:
        os.dup2(write_end, 1)
        reader.start()
        run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
        rc = gate_times.timed("gate2", tmp_path, run, log_path=log, fail_on_skip=True)
    finally:
        os.dup2(saved, 1)
        os.close(saved)
        os.close(write_end)
        reader.join(5)
        os.close(read_end)
    assert rc == 1


def test_gate2_fails_closed_when_a_reader_hits_eio(_isolate_home, tmp_path, monkeypatch):
    real_read = os.read

    def eio(fd, size):
        if threading.current_thread().name.startswith("psrw-gate-reader"):
            raise OSError(5, "Input/output error")
        return real_read(fd, size)

    monkeypatch.setattr(gate_times.os, "read", eio)
    sh = _script(tmp_path / "integration.sh", "echo '[gate-skip] unseen'\nexit 0")
    log = tmp_path / "out.log"
    run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
    assert gate_times.timed("gate2", tmp_path, run, log_path=log, fail_on_skip=True) != 0
    row = _lines(_isolate_home)[-1]
    assert (row["result"], row["skips"]) == ("fail", None)


def test_a_never_drained_terminal_cannot_block_the_timing_row(_isolate_home, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_times, "_DRAIN_SECS", 0.2)
    sh = _script(tmp_path / "integration.sh",
                 "head -c 300000 /dev/zero | tr '\\0' x\necho\necho '[gate-skip] last'")
    log = tmp_path / "out.log"
    read_end, write_end = os.pipe()
    saved = os.dup(1), os.dup(2)
    done = []

    def gate():
        run = lambda: gate_times.run_teed([str(sh)], cwd=tmp_path, env=dict(os.environ), log=log)
        done.append(gate_times.timed("gate2", tmp_path, run, log_path=log, fail_on_skip=True))

    worker = threading.Thread(target=gate, daemon=True)
    try:
        os.dup2(write_end, 1)
        os.dup2(write_end, 2)
        worker.start()
        worker.join(15)  # nothing reads the pipe while the gate runs
        returned = list(done)
    finally:
        os.set_blocking(read_end, False)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:  # release the stalled printer before restoring the fds
            try:
                os.read(read_end, 65536)
            except BlockingIOError:
                time.sleep(0.05)
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, write_end, read_end):
            os.close(fd)
    assert returned == [1]
    assert _lines(_isolate_home)[-1]["skips"] == 1
