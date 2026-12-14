import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from lib import gate_lock
from lib.state import file_lock

ENGINE = Path(__file__).resolve().parent.parent


def _hold(weight="heavy", label="holder"):
    held, release = threading.Event(), threading.Event()

    def holder():
        with gate_lock.gate_slot(label, weight=weight):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    return release, t


def _child(lock_dir, code, **env):
    full = {**os.environ, "PSRW_GATE_LOCK_DIR": str(lock_dir), "PSRW_GATE_SLOTS": "1", **env}
    return subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ENGINE)!r})\n{code}"],
                          env=full, capture_output=True, text=True, timeout=30)


# ---- timeout ----------------------------------------------------------------

def test_default_timeout_is_per_weight():
    assert gate_lock._timeout_from_env(None, "light") == 600.0
    assert gate_lock._timeout_from_env(None, "heavy") == 3600.0
    assert gate_lock._timeout_from_env() == 3600.0


@pytest.mark.parametrize("raw,expected", [
    ("45", 45.0), ("0", 0.1), ("-5", 0.1), ("0.2", 0.2), ("999999", 14400.0),
])
def test_timeout_env_is_clamped_for_both_weights(monkeypatch, raw, expected):
    monkeypatch.setenv("PSRW_GATE_LOCK_TIMEOUT", raw)
    assert gate_lock._timeout_from_env(None, "light") == expected
    assert gate_lock._timeout_from_env(None, "heavy") == expected


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "abc", "10m"])
def test_invalid_timeout_env_falls_back_loudly(monkeypatch, capsys, raw):
    monkeypatch.setenv("PSRW_GATE_LOCK_TIMEOUT", raw)
    assert gate_lock._timeout_from_env(None, "light") == 600.0
    assert f"ignored invalid PSRW_GATE_LOCK_TIMEOUT={raw!r}" in capsys.readouterr().err


def test_explicit_timeout_argument_beats_env(monkeypatch):
    monkeypatch.setenv("PSRW_GATE_LOCK_TIMEOUT", "45")
    assert gate_lock._timeout_from_env(0.3, "light") == 0.3


@pytest.mark.parametrize("timeout,expected", [
    (float("inf"), 3600.0), (float("-inf"), 3600.0), (float("nan"), 3600.0), ("abc", 3600.0), ([], 3600.0),
    (1e12, 14400.0), (-5, 0.0), (0, 0.0), ("7", 7.0),
])
def test_explicit_timeout_is_always_finite_and_capped(timeout, expected):
    assert gate_lock._timeout_from_env(timeout, "heavy") == expected


@pytest.mark.parametrize("timeout", [float("inf"), float("nan"), 1e12, "abc"])
@pytest.mark.parametrize("poll", [0.02, 0, -1, float("nan"), float("inf"), None])
def test_the_wait_ends_whatever_timeout_and_poll_are_passed(tmp_path, monkeypatch, timeout, poll):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    monkeypatch.setattr(gate_lock, "TIMEOUTS", {"light": 0.2, "heavy": 0.2})
    monkeypatch.setattr(gate_lock, "MAX_TIMEOUT", 0.3)
    release, t = _hold()
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="no heavy gate slot free"):
            with gate_lock.gate_slot("waiter", poll=poll, timeout=timeout):
                pass
        assert time.monotonic() - t0 < 5
    finally:
        release.set()
        t.join()


# ---- weight -----------------------------------------------------------------

@pytest.mark.parametrize("content,expected,warns", [
    (None, "heavy", False),
    ("{not json", "heavy", False),
    ("[]", "heavy", False),
    ('{"version": "1.0"}', "heavy", False),
    ('{"gate_weight": "heavy"}', "heavy", False),
    ('{"gate_weight": "light"}', "light", False),
    ('{"gate_weight": "Light"}', "heavy", True),
    ('{"gate_weight": "lite"}', "heavy", True),
    ('{"gate_weight": 1}', "heavy", True),
    ('{"gate_weight": true}', "heavy", True),
    ('{"gate_weight": null}', "heavy", True),
    ('{"gate_weight": {"gate1": "light"}}', "heavy", True),
])
def test_weight_for(tmp_path, capsys, content, expected, warns):
    if content is not None:
        (tmp_path / ".release.json").write_text(content)
    assert gate_lock.weight_for(tmp_path) == expected
    assert ("ignored invalid gate_weight" in capsys.readouterr().err) is warns


@pytest.mark.parametrize("raw,constrained,expected", [
    (None, False, 2), ("3", False, 3), ("1", False, 1), ("0", False, 0), ("-4", False, 0),
    (None, True, 1), ("3", True, 1), ("1", True, 1), ("0", True, 0),
    ("off", False, 0), ("two", True, 0),
])
def test_light_slots(monkeypatch, raw, constrained, expected):
    monkeypatch.setattr(gate_lock, "_auto_slots", lambda: (1, "pressure") if constrained else (2, "ok"))
    if raw is None:
        monkeypatch.delenv("PSRW_GATE_LIGHT_SLOTS", raising=False)
    else:
        monkeypatch.setenv("PSRW_GATE_LIGHT_SLOTS", raw)
    assert gate_lock._light_slots() == expected


def test_pressure_clamps_both_pools_but_never_starves_light(monkeypatch):
    monkeypatch.setattr(gate_lock, "_memory_pressured", lambda *_: (True, "free=9%"))
    monkeypatch.setattr(gate_lock, "_auto_slots", lambda: (1, "free=9%"))
    monkeypatch.setenv("PSRW_GATE_SLOTS", "4")
    monkeypatch.setenv("PSRW_GATE_LIGHT_SLOTS", "4")
    assert gate_lock._pool("heavy") == ("heavy", "slot", 1)
    assert gate_lock._pool("light") == ("light", "light", 1)


# ---- pools ------------------------------------------------------------------

def test_light_gate_does_not_wait_behind_a_full_heavy_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    release, t = _hold("heavy")
    t0 = time.monotonic()
    with gate_lock.gate_slot("light", poll=0.05, timeout=2, weight="light") as slot:
        assert slot == 0
        assert (tmp_path / "light0.lock").read_text().strip()
    assert time.monotonic() - t0 < 1
    release.set()
    t.join()


def test_heavy_gate_never_takes_a_light_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    release, t = _hold("heavy")
    with pytest.raises(TimeoutError, match="no heavy gate slot free"):
        with gate_lock.gate_slot("heavy2", poll=0.05, timeout=0.3):
            pass
    release.set()
    t.join()
    assert not (tmp_path / "light0.lock").exists()


def test_light_pool_has_its_own_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "LIGHT_SLOTS", 1)
    release, t = _hold("light")
    with pytest.raises(TimeoutError, match="no light gate slot free"):
        with gate_lock.gate_slot("light2", poll=0.05, timeout=0.3, weight="light"):
            pass
    with gate_lock.gate_slot("heavy", timeout=1):
        pass
    release.set()
    t.join()


def test_light_pool_off_sends_light_gates_to_the_heavy_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    monkeypatch.setenv("PSRW_GATE_LIGHT_SLOTS", "0")
    (tmp_path / ".release.json").write_text('{"gate_weight": "light"}')
    assert gate_lock.weight_for(tmp_path) == "heavy"
    assert gate_lock._pool("light") == ("heavy", "slot", 1)
    release, t = _hold("heavy")
    with pytest.raises(TimeoutError, match="no heavy gate slot free"):
        with gate_lock.gate_slot("light", poll=0.05, timeout=0.3, weight="light"):
            pass
    release.set()
    t.join()
    with gate_lock.gate_slot("light", timeout=1, weight="light"):
        assert json.loads((tmp_path / "slot0.lock").read_text())["weight"] == "heavy"
    assert not (tmp_path / "light0.lock").exists()


def test_on_timeout_fires_once_with_the_wait_and_never_on_success(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    waits = []
    with gate_lock.gate_slot("free", timeout=1, on_timeout=waits.append):
        pass
    assert waits == []
    release, t = _hold("heavy")

    def broken(_waited):
        waits.append(_waited)
        raise RuntimeError("telemetry is down")

    with pytest.raises(TimeoutError, match="no heavy gate slot free"):
        with gate_lock.gate_slot("waiter", poll=0.05, timeout=0.3, on_timeout=broken):
            pass
    release.set()
    t.join()
    assert len(waits) == 1 and 0.3 <= waits[0] < 2


def test_cap_is_re_read_while_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "PROGRESS_INTERVAL", 0.1)
    caps = iter([1])
    monkeypatch.setattr(gate_lock, "_slots_from_env", lambda: next(caps, 2))
    fd = os.open(tmp_path / "slot0.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with gate_lock.gate_slot("waiter", poll=0.05, timeout=3) as slot:
            assert slot == 1
    finally:
        os.close(fd)


def test_burst_never_exceeds_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "LIGHT_SLOTS", 2)
    running, peak, done, guard = [0], [0], [0], threading.Lock()

    def work():
        with gate_lock.gate_slot("burst", poll=0.01, timeout=10, weight="light"):
            with guard:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.05)
            with guard:
                running[0] -= 1
                done[0] += 1

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert done[0] == 8
    assert peak[0] == 2
    assert os.environ.get("PSRW_GATE_HELD") is None


# ---- holder record and wait output -------------------------------------------

def test_holder_record_is_written_then_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    meta = {"repo": "atlas-world-svc", "feature": "F-412", "gate": "gate1", "cmd": "precheck.sh", "pid": -1}
    with gate_lock.gate_slot("gate1 atlas-world-svc F-412", weight="light", meta=meta):
        rec = json.loads((tmp_path / "light0.lock").read_text())
        assert rec["pid"] == os.getpid()
        assert rec["weight"] == "light"
        assert rec["label"] == "gate1 atlas-world-svc F-412"
        assert (rec["repo"], rec["feature"], rec["gate"], rec["cmd"]) == ("atlas-world-svc", "F-412", "gate1", "precheck.sh")
        assert datetime.fromisoformat(rec["acquired_at"]).tzinfo is not None
    assert (tmp_path / "light0.lock").read_text() == ""


def test_waiter_names_the_holder_and_timeout_repeats_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    release, t = _hold("heavy", "gate2 joy-quest release/1.38")
    with pytest.raises(TimeoutError) as exc:
        with gate_lock.gate_slot("gate1 atlas-world-svc F-412", poll=0.05, timeout=0.3):
            pass
    release.set()
    t.join()
    want = rf"slot0: pid={os.getpid()} gate2 joy-quest release/1\.38 running \ds"
    err = capsys.readouterr().err
    assert re.search(r"gate1 atlas-world-svc F-412: waiting 0s/0s for a heavy gate slot \(max 1\); held by: " + want, err)
    assert re.search(r"no heavy gate slot free after 0s \(gate1 atlas-world-svc F-412\); held by: " + want, str(exc.value))


def test_waiter_names_a_gate_admitted_before_the_cap_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 3)
    early = [_hold("heavy", label=f"early{i}") for i in range(2)]
    (tmp_path / "slot2.lock").write_text("47338 gate1 long-gone\n")
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    with pytest.raises(TimeoutError) as err:
        with gate_lock.gate_slot("waiter", poll=0.05, timeout=0.3):
            pass
    for release, t in early:
        release.set()
        t.join()
    assert re.search(r"held by: slot0: pid=\d+ early0 running \ds, slot1: pid=\d+ early1 running \ds$", str(err.value))


def test_progress_lines_are_throttled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    monkeypatch.setattr(gate_lock, "PROGRESS_INTERVAL", 0.25)
    release, t = _hold("heavy")
    with pytest.raises(TimeoutError):
        with gate_lock.gate_slot("waiter", poll=0.02, timeout=0.6):
            pass
    release.set()
    t.join()
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "waiter: waiting" in ln]
    assert 2 <= len(lines) <= 4, lines


def test_acquire_after_a_wait_is_announced_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    release, t = _hold("heavy")
    threading.Timer(0.2, release.set).start()
    with gate_lock.gate_slot("waiter", poll=0.05, timeout=5):
        pass
    t.join()
    assert capsys.readouterr().err.count("waiter: got slot0.lock after") == 1
    with gate_lock.gate_slot("no-wait", timeout=1):
        pass
    assert "no-wait: got" not in capsys.readouterr().err


def test_legacy_plain_text_holder_is_shown_verbatim(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    fd = os.open(tmp_path / "slot0.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.write(fd, b"99999 gate1 F-412-old-engine\n")
    try:
        with pytest.raises(TimeoutError, match="slot0: 99999 gate1 F-412-old-engine"):
            with gate_lock.gate_slot("waiter", poll=0.05, timeout=0.2):
                pass
    finally:
        os.close(fd)


def test_killed_holder_frees_the_slot_at_once(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys, time; sys.path.insert(0, {str(ENGINE)!r})\n"
         "from lib.gate_lock import gate_slot\n"
         "with gate_slot('doomed'):\n    print('held', flush=True); time.sleep(60)\n"],
        env={**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path), "PSRW_GATE_SLOTS": "1"},
        stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "held"
        stale = json.loads((tmp_path / "slot0.lock").read_text())
        assert stale["pid"] == proc.pid
        proc.send_signal(signal.SIGKILL)
        proc.wait(5)
        assert (tmp_path / "slot0.lock").read_text().strip(), "SIGKILL leaves the record behind"
        t0 = time.monotonic()
        res = _child(tmp_path, "from lib.gate_lock import gate_slot\n"
                               "with gate_slot('next', poll=0.05, timeout=5) as s:\n    print(s)\n")
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "0"
        assert "waiting" not in res.stderr
        assert time.monotonic() - t0 < 3
    finally:
        proc.kill()


# ---- re-entrancy ---------------------------------------------------------------

NESTED = ("from lib.gate_lock import gate_slot\n"
          "with gate_slot('inner', poll=0.05, timeout=0.5) as s:\n    print('inner ran', s)\n")
ROOMY = "from lib import gate_lock\ngate_lock.SLOTS = 3\n"
LOCKS = ("from pathlib import Path\nfrom lib.state import file_lock\n"
         "with file_lock(Path({target!r})):\n    print('locked')\n")


def _via(code: str) -> str:
    """The same code, one process further from the holder: its parent is not the holder."""
    inner = f"import sys; sys.path.insert(0, {str(ENGINE)!r})\n{code}"
    return f"import subprocess, sys\nsys.exit(subprocess.run([sys.executable, '-c', {inner!r}]).returncode)\n"


def _holder_process(lock_dir):
    proc = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys, time; sys.path.insert(0, {str(ENGINE)!r})\n"
         "from lib.gate_lock import gate_slot\n"
         "with gate_slot('other gate'):\n    print('held', flush=True); time.sleep(60)\n"],
        env={**os.environ, "PSRW_GATE_LOCK_DIR": str(lock_dir), "PSRW_GATE_SLOTS": "1"},
        stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_only_a_direct_child_of_the_holder_reuses_its_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    with gate_lock.gate_slot("outer"):
        assert os.environ["PSRW_GATE_HELD"] == f"slot0.lock:{os.getpid()}"
        child = _child(tmp_path, NESTED)
        assert child.returncode == 0, child.stderr
        assert child.stdout.strip() == "inner ran None"
        assert "already inside gate slot slot0.lock" in child.stderr
        grandchild = _child(tmp_path, _via(ROOMY + NESTED))
        assert grandchild.returncode == 0, grandchild.stderr
        assert grandchild.stdout.strip() == "inner ran 1"
        assert "already inside" not in grandchild.stderr
        assert (f"inside gate slot slot0.lock, but not a direct child of its holder (pid {os.getpid()}): "
                f"taking a slot of its own, without waiting") in grandchild.stderr
        without = _child(tmp_path, NESTED, PSRW_GATE_HELD="")
        assert without.returncode != 0 and "TimeoutError" in without.stderr
        noisy = _child(tmp_path, NESTED, PSRW_GATE_HELD=f"../../etc/passwd:1,,slot7.lock:1,slot0.lock:{os.getpid()}")
        assert noisy.returncode == 0 and noisy.stdout.strip() == "inner ran None", noisy.stderr
        long_chain = f"slot0.lock:{os.getpid()}," + "x," * 300 + ",".join(f"slot{i}.lock:1" for i in range(1, 301))
        buried = _child(tmp_path, NESTED, PSRW_GATE_HELD=long_chain)
        assert buried.returncode == 0 and buried.stdout.strip() == "inner ran None", "a long chain must not push out a live entry"
        asked = _child(tmp_path, "from lib import gate_lock\nprint(gate_lock.refuse_inside_slot('idea'))",
                       PSRW_GATE_HELD=long_chain)
        assert asked.stdout.strip() == "True", asked.stderr
    assert os.environ.get("PSRW_GATE_HELD") is None


def test_a_copied_marker_never_lets_an_unrelated_process_reuse_a_slot(tmp_path):
    other = _holder_process(tmp_path)
    try:
        res = _child(tmp_path, ROOMY + NESTED, PSRW_GATE_HELD=f"slot0.lock:{other.pid}")
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "inner ran 1"
        assert "already inside" not in res.stderr
        assert f"not a direct child of its holder (pid {other.pid})" in res.stderr
    finally:
        other.kill()
        other.wait(5)


TWO_SLOTS = "from lib import gate_lock\ngate_lock._memory_pressured = lambda: (False, '')\n"


def test_a_command_inside_a_slot_never_waits_for_another_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    patient = NESTED.replace("timeout=0.5", "timeout=25")
    with gate_lock.gate_slot("outer"):
        t0 = time.monotonic()
        res = _child(tmp_path, _via(patient))
        assert time.monotonic() - t0 < 10
        assert res.returncode != 0
        assert ("GateNestingError: no heavy gate slot is free for 'inner', and a command inside gate slot slot0.lock "
                f"(held by pid {os.getpid()}) never waits for another one; held by: slot0: pid={os.getpid()} outer") in res.stderr
        assert "inner ran" not in res.stdout and "for a heavy gate slot" not in res.stderr


def test_two_gates_that_each_nest_a_gate_cannot_wait_on_each_other(tmp_path):
    step = _via(TWO_SLOTS + NESTED.replace("timeout=0.5", "timeout=25"))
    outer = (TWO_SLOTS + "import subprocess, sys\n"
             "with gate_lock.gate_slot(sys.argv[1]):\n"
             "    print('held', flush=True)\n    sys.stdin.readline()\n"
             f"    rc = subprocess.run([sys.executable, '-c', {step!r}]).returncode\n"
             "    print('inner done', rc, flush=True)\n    sys.stdin.readline()\n")
    env = {**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path), "PSRW_GATE_SLOTS": "2"}
    gates = [subprocess.Popen([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ENGINE)!r})\n{outer}", name],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for name in ("gate-a", "gate-b")]
    try:
        assert [g.stdout.readline().strip() for g in gates] == ["held", "held"]
        t0 = time.monotonic()
        for g in gates:
            g.stdin.write("run the inner gate\n")
            g.stdin.flush()
        done = [g.stdout.readline().strip() for g in gates]
        assert time.monotonic() - t0 < 10, "neither inner gate may wait for the slot the other outer gate holds"
        assert done == ["inner done 1", "inner done 1"]
        errs = [g.communicate("exit\n", timeout=20)[1] for g in gates]
        assert all("never waits for another one" in err for err in errs), errs
    finally:
        for g in gates:
            g.kill()


def test_a_three_level_chain_fails_at_once_when_its_own_ancestors_hold_every_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    deepest = _via(TWO_SLOTS + NESTED.replace("timeout=0.5", "timeout=25"))
    middle = (TWO_SLOTS + "import subprocess, sys\nwith gate_lock.gate_slot('middle', timeout=5) as s:\n"
              f"    print('middle ran', s, flush=True)\n    sys.exit(subprocess.run([sys.executable, '-c', {deepest!r}]).returncode)\n")
    with gate_lock.gate_slot("outer"):
        t0 = time.monotonic()
        res = _child(tmp_path, _via(middle), PSRW_GATE_SLOTS="2")
        assert time.monotonic() - t0 < 10
    assert res.stdout.strip() == "middle ran 1", res.stderr
    assert res.returncode != 0
    assert "no heavy gate slot is free for 'inner', and a command inside gate slot slot1.lock" in res.stderr


def test_psrw_verbs_refuse_inside_a_slot_and_run_outside_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    assert gate_lock.refuse_inside_slot("ship") is False
    assert capsys.readouterr().err == ""
    code = "from lib import gate_lock\nprint(gate_lock.refuse_inside_slot('ship'))"
    with gate_lock.gate_slot("outer"):
        assert gate_lock.refuse_inside_slot("ship") is False, "the holder itself is not inside a slot"
        for res in (_child(tmp_path, code), _child(tmp_path, _via(code))):
            assert res.stdout.strip() == "True", res.stderr
            assert "psrw ship cannot run inside gate slot slot0.lock" in res.stderr
    after = _child(tmp_path, code)
    assert after.stdout.strip() == "False" and after.stderr == ""


LOCK_TAKERS = [
    ("new_idea.py", ["a title"], "idea"),
    ("promote_idea_to_refined.py", ["I-001"], "refine"),
    ("init_work_refined_backlog.py", ["F-001"], "claim"),
    ("unclaim.py", ["F-001"], "unclaim"),
    ("epic.py", ["open", "a title"], "epic open"),
    ("epic.py", ["fanout", "E-001", "slice"], "epic fanout"),
    ("epic.py", ["verify", "E-001"], "epic verify"),
    ("epic.py", ["sync"], "epic sync"),
    ("gc_worktrees.py", ["--apply"], "gc --apply"),
    ("sync_feature.py", [], "sync"),
    ("ship_current_work_to_release.py", [], "ship"),
    ("sync_main.py", [], "sync-main"),
    ("promote_release.py", [], "promote"),
]


@pytest.mark.parametrize("script,argv,verb", LOCK_TAKERS, ids=[verb for _, _, verb in LOCK_TAKERS])
def test_every_command_that_takes_a_repo_lock_refuses_inside_a_slot(tmp_path, monkeypatch, script, argv, verb):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path / "locks")
    run = "import subprocess, sys\nsys.exit(subprocess.run([sys.executable, *sys.argv[1:]]).returncode)\n"
    env = {**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path / "locks")}
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    with gate_lock.gate_slot("outer"):
        env["PSRW_GATE_HELD"] = os.environ["PSRW_GATE_HELD"]
        res = subprocess.run([sys.executable, "-c", run, str(ENGINE / "scripts" / script), *argv],
                             cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == 1, res.stderr
    assert res.stderr.strip() == (f"ERROR: psrw {verb} cannot run inside gate slot slot0.lock (PSRW_GATE_HELD): "
                                  f"run it outside psrw-gate-exec and outside gate scripts")
    assert list(cwd.iterdir()) == [], "refused before it wrote anything"


@pytest.mark.parametrize("script,argv,code,says", [
    ("epic.py", ["plan", "E-404", "--slices", "I-001"], 1, "ERROR: No release in progress"),
    ("gc_worktrees.py", ["--json"], 0, "[]"),
], ids=["epic plan", "gc report"])
def test_read_only_commands_still_run_inside_a_slot(tmp_repo_with_release, tmp_path, monkeypatch, script, argv, code, says):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path / "locks")
    env = {**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path / "locks")}
    with gate_lock.gate_slot("outer"):
        env["PSRW_GATE_HELD"] = os.environ["PSRW_GATE_HELD"]
        res = subprocess.run([sys.executable, str(ENGINE / "scripts" / script), *argv],
                             cwd=tmp_repo_with_release, env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == code and says in res.stdout + res.stderr, res.stdout + res.stderr
    assert "gate slot" not in res.stderr and "Traceback" not in res.stderr


def test_every_script_that_takes_a_repo_lock_asks_first():
    locking_libs = sorted(p.stem for p in (ENGINE / "lib").glob("*.py") if "with file_lock(" in p.read_text())
    assert locking_libs == ["epic_gate", "gate_cache"]
    reaches_a_lock = re.compile(
        r"with file_lock\(|^from lib\.(?:" + "|".join(locking_libs) + r") import|^from scripts\.epic import\b.*\bepic_sync\b",
        re.M,
    )
    takers = [p for p in sorted((ENGINE / "scripts").glob("*.py")) if reaches_a_lock.search(p.read_text())]
    assert {p.name for p in takers} >= {script for script, _, _ in LOCK_TAKERS}
    assert [p.name for p in takers if "refuse_inside_slot(" not in p.read_text()] == []


def test_repo_locks_are_refused_anywhere_inside_a_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    code = LOCKS.format(target=str(tmp_path / "_release"))
    with gate_lock.gate_slot("outer"):
        with file_lock(tmp_path / "_release"):
            pass
        for res in (_child(tmp_path, code), _child(tmp_path, _via(code))):
            assert res.returncode != 0
            assert "GateNestingError: a psrw repo lock cannot be taken inside gate slot slot0.lock" in res.stderr
            assert "locked" not in res.stdout
    after = _child(tmp_path, code)
    assert after.returncode == 0 and after.stdout.strip() == "locked", after.stderr


def test_a_lock_holder_waiting_for_the_slot_cannot_be_deadlocked_from_inside_it(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    target = tmp_path / "_release"
    waiter = subprocess.Popen(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {str(ENGINE)!r})\n"
         "from pathlib import Path\nfrom lib.gate_lock import gate_slot\nfrom lib.state import file_lock\n"
         f"with file_lock(Path({str(target)!r})):\n"
         "    print('locked', flush=True)\n"
         "    with gate_slot('ship after merge', poll=0.05, timeout=20):\n        print('got the slot', flush=True)\n"],
        env={**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path), "PSRW_GATE_SLOTS": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with gate_lock.gate_slot("outer"):
            assert waiter.stdout.readline().strip() == "locked"
            t0 = time.monotonic()
            inside = _child(tmp_path, LOCKS.format(target=str(target)))
            assert time.monotonic() - t0 < 10, "the nested command must not block on the lock"
            assert inside.returncode != 0 and "GateNestingError" in inside.stderr
        assert waiter.stdout.readline().strip() == "got the slot"
        assert waiter.wait(10) == 0
    finally:
        waiter.kill()


def test_heavy_gate_inside_a_light_slot_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    with gate_lock.gate_slot("outer", weight="light"):
        for _ in range(2):
            heavy = _child(tmp_path, NESTED)
            assert heavy.returncode != 0
            assert "GateNestingError: heavy gate 'inner' cannot run inside light gate slot light0.lock" in heavy.stderr
            assert "inner ran" not in heavy.stdout
        assert not list(tmp_path.glob("slot*.lock")), "a rejected heavy gate takes no slot at all"
        light = _child(tmp_path, NESTED.replace("timeout=0.5", "timeout=0.5, weight='light'"))
        assert light.returncode == 0 and light.stdout.strip() == "inner ran None", light.stderr
        deeper = _child(tmp_path, _via(NESTED))
        assert deeper.returncode == 0 and deeper.stdout.strip() == "inner ran 0", deeper.stderr
        assert json.loads((tmp_path / "light0.lock").read_text())["weight"] == "light"
    assert (tmp_path / "slot0.lock").read_text() == "", "the deeper heavy gate held, then freed, a heavy slot"


INNER_GATE = """import os, subprocess, sys
sys.path.insert(0, {engine!r})
from lib import gate_lock
gate_lock._memory_pressured = lambda: (False, '')

def report(when):
    here = gate_lock.refuse_inside_slot('idea')
    try:
        gate_lock.forbid_repo_lock_inside_slot()
        lock = 'open'
    except gate_lock.GateNestingError:
        lock = 'refused'
    child = subprocess.run([sys.executable, {probe!r}], capture_output=True, text=True, timeout=15).stdout.split()
    print(when, here, lock, *child, os.environ.get('PSRW_GATE_HELD'), flush=True)

report('before')
with gate_lock.gate_slot('inner') as slot:
    report(f'during{{slot}}')
    held = subprocess.run([sys.executable, {new_idea!r}, 'a title'], capture_output=True, text=True, timeout=15)
    print('idea-during', held.returncode, held.stderr.strip()[:44], flush=True)
    late = subprocess.Popen([sys.executable, {probe!r}, 'wait'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
report('after')
print('started-during-asked-after', *late.communicate('now\\n', timeout=15)[0].split(), flush=True)
idea = subprocess.run([sys.executable, {new_idea!r}, 'a title'], capture_output=True, text=True, timeout=15)
print('idea', idea.returncode, idea.stderr.strip()[:60], flush=True)
"""
PROBE = """import sys
sys.path.insert(0, {engine!r})
from pathlib import Path
from lib import gate_lock
from lib.state import file_lock
if sys.argv[1:] == ['wait']:
    sys.stdin.readline()
try:
    with file_lock(Path({target!r})):
        lock = 'locked'
except gate_lock.GateNestingError:
    lock = 'refused'
print(gate_lock.refuse_inside_slot('idea'), lock)
"""


def test_taking_and_freeing_an_inner_slot_never_hides_the_outer_one(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path / "locks")
    target = tmp_path / "_release"
    probe, inner, cwd = tmp_path / "probe.py", tmp_path / "inner.py", tmp_path / "cwd"
    probe.write_text(PROBE.format(engine=str(ENGINE), target=str(target)))
    inner.write_text(INNER_GATE.format(engine=str(ENGINE), probe=str(probe),
                                       new_idea=str(ENGINE / "scripts" / "new_idea.py")))
    cwd.mkdir()
    one_level_down = "import subprocess, sys\nsys.exit(subprocess.run([sys.executable, sys.argv[1]]).returncode)\n"
    env = {**os.environ, "PSRW_GATE_LOCK_DIR": str(tmp_path / "locks"), "PSRW_GATE_SLOTS": "2"}
    me = os.getpid()
    with file_lock(target), gate_lock.gate_slot("ship after its merge"):
        env["PSRW_GATE_HELD"] = os.environ["PSRW_GATE_HELD"]
        res = subprocess.run([sys.executable, "-c", one_level_down, str(inner)],
                             cwd=cwd, env=env, capture_output=True, text=True, timeout=90)
    lines = res.stdout.splitlines()
    assert res.returncode == 0 and len(lines) == 6, res.stdout + res.stderr[-600:]
    assert lines[0] == f"before True refused True refused slot0.lock:{me}"
    assert re.fullmatch(rf"during1 True refused True refused slot0\.lock:{me},slot1\.lock:\d+", lines[1]), lines[1]
    assert lines[2] == "idea-during 1 ERROR: psrw idea cannot run inside gate slot"
    assert lines[3] == f"after True refused True refused slot0.lock:{me}", "freeing slot1 must hand the outer marker back"
    assert lines[4] == "started-during-asked-after True refused"
    assert lines[5].startswith("idea 1 ERROR: psrw idea cannot run inside gate slot slot0.lock"), lines[5]
    assert list(cwd.iterdir()) == []
    outside = subprocess.run([sys.executable, str(probe)], env=env, capture_output=True, text=True, timeout=15)
    assert outside.stdout.split() == ["False", "locked"], "with the outer gate gone nothing is refused"


def test_no_sharing_when_the_parent_holds_more_than_one_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    me = os.getpid()
    roomy = ROOMY + "gate_lock.LIGHT_SLOTS = 3\n"
    heavy_thread = _hold("heavy", "heavy thread")
    light_thread = _hold("light", "light thread")
    try:
        assert os.environ["PSRW_GATE_HELD"] == f"slot0.lock:{me},light0.lock:{me}"
        heavy = _child(tmp_path, roomy + NESTED)
        assert heavy.returncode == 0 and heavy.stdout.strip() == "inner ran 1", heavy.stderr
        light = _child(tmp_path, roomy + NESTED.replace("timeout=0.5", "timeout=0.5, weight='light'"))
        assert light.returncode == 0 and light.stdout.strip() == "inner ran 1", light.stderr
        for res in (heavy, light):
            assert "already inside" not in res.stderr and "GateNestingError" not in res.stderr
            assert f"its parent (pid {me}) holds 2 slots and the one that covers it cannot be told" in res.stderr
        full = _child(tmp_path, NESTED.replace("timeout=0.5", "timeout=25"))
        assert full.returncode != 0 and "never waits for another one" in full.stderr
        asked = _child(tmp_path, "from lib import gate_lock\nprint(gate_lock.refuse_inside_slot('ship'))")
        assert asked.stdout.strip() == "True"
        light_thread[0].set()
        light_thread[1].join()
        assert os.environ["PSRW_GATE_HELD"] == f"slot0.lock:{me}"
        alone = _child(tmp_path, NESTED)
        assert alone.returncode == 0 and alone.stdout.strip() == "inner ran None", alone.stderr
    finally:
        for release, thread in (heavy_thread, light_thread):
            release.set()
            thread.join()
    assert os.environ.get("PSRW_GATE_HELD") is None


@pytest.mark.parametrize("marker", [
    "slot0.lock:{dead}",       # slot is free: the marker outlived its gate
    "slot1.lock:{dead},slot0.lock:{dead}", ",,slot0.lock:{dead},,x", "slot0.lock:1," * 5000,
    "slot0.lock:{other}",      # slot is held, but by a different pid than the marker names
    "slot0.lock:notapid", "../../etc/passwd:1", "slot0.lock", ":", "",
    "slot0.lock:²",            # str.isdigit() accepts it, int() does not
    pytest.param("slot0.lock:" + "9" * 5000, id="pid-too-long-for-int"),
])
def test_stale_or_malformed_marker_is_ignored(tmp_path, marker):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    held_by_other = "{other}" in marker
    fd = None
    if held_by_other:
        fd = os.open(tmp_path / "slot0.lock", os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, json.dumps({"pid": os.getpid(), "label": "someone else"}).encode())
    try:
        res = _child(tmp_path, NESTED, PSRW_GATE_HELD=marker.format(dead=dead.pid, other=dead.pid))
    finally:
        if fd is not None:
            os.close(fd)
    if held_by_other:
        assert res.returncode != 0 and "TimeoutError" in res.stderr
    else:
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "inner ran 0"
    assert "already inside" not in res.stderr


def test_marker_is_restored_when_slots_nest_in_one_process(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 2)
    with gate_lock.gate_slot("a") as a:
        outer = os.environ["PSRW_GATE_HELD"]
        with gate_lock.gate_slot("b", timeout=1) as b:
            assert {a, b} == {0, 1}
            assert os.environ["PSRW_GATE_HELD"] != outer
        assert os.environ["PSRW_GATE_HELD"] == outer
    assert os.environ.get("PSRW_GATE_HELD") is None


def test_marker_and_record_are_cleared_when_the_body_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    with pytest.raises(RuntimeError):
        with gate_lock.gate_slot("a"):
            raise RuntimeError("gate blew up")
    assert os.environ.get("PSRW_GATE_HELD") is None
    assert (tmp_path / "slot0.lock").read_text() == ""


def test_relative_lock_dir_env_is_exported_as_absolute_for_children_that_chdir(tmp_path, monkeypatch):
    parent_cwd = tmp_path / "parent"
    child_cwd = tmp_path / "child"
    parent_cwd.mkdir()
    child_cwd.mkdir()
    monkeypatch.chdir(parent_cwd)
    monkeypatch.setenv("PSRW_GATE_LOCK_DIR", "rel-locks")
    monkeypatch.setattr(gate_lock, "LOCK_DIR", gate_lock._DEFAULT_LOCK_DIR)
    engine_root = str(Path(__file__).resolve().parents[1])
    probe = (
        f"import sys; sys.path.insert(0, {engine_root!r}); "
        "from lib import gate_lock; "
        "from lib.state import file_lock; "
        "refused = gate_lock.refuse_inside_slot('ship'); "
        "backstop = False\n"
        "try:\n"
        f"    with file_lock({str(tmp_path / 'target.lock')!r}): pass\n"
        "except gate_lock.GateNestingError:\n"
        "    backstop = True\n"
        "print(refused, backstop)\n"
    )
    with gate_lock.gate_slot("rel-parent"):
        assert Path(os.environ["PSRW_GATE_LOCK_DIR"]).is_absolute()
        res = subprocess.run([sys.executable, "-c", probe], cwd=child_cwd, capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "True True", res.stdout + res.stderr
    assert os.environ.get("PSRW_GATE_LOCK_DIR") == "rel-locks"
    assert os.environ.get("PSRW_GATE_HELD") is None


def test_short_write_aborts_before_advertise_and_releases_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    real_write = os.write
    monkeypatch.setattr(gate_lock.os, "write", lambda fd, data: real_write(fd, data[:1]))
    entered = False
    with pytest.raises(OSError, match="short write"):
        with gate_lock.gate_slot("short-write"):
            entered = True
    assert not entered
    assert os.environ.get("PSRW_GATE_HELD") is None
    assert (tmp_path / "slot0.lock").read_text() == ""
    assert not gate_lock._flock_held(tmp_path / "slot0.lock")


def test_bounded_handles_huge_int_without_overflow():
    assert gate_lock._bounded(10 ** 400, 0.01, 60.0) is None
