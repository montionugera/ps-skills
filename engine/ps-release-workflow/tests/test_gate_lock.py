import threading

import pytest

from lib import gate_lock

REAL_AUTO_SLOTS = gate_lock._auto_slots
REAL_MEMORY_PRESSURED = gate_lock._memory_pressured


def test_second_holder_times_out_when_only_one_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    held = threading.Event()
    release = threading.Event()

    def holder():
        with gate_lock.gate_slot("holder"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    with pytest.raises(TimeoutError):
        with gate_lock.gate_slot("waiter", poll=0.05, timeout=0.3):
            pass
    release.set()
    t.join()


def test_slot_is_reusable_after_release(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    with gate_lock.gate_slot("a"):
        pass
    with gate_lock.gate_slot("b", timeout=1):
        pass


def test_two_slots_allow_two_holders(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 2)
    with gate_lock.gate_slot("a") as a:
        with gate_lock.gate_slot("b", timeout=1) as b:
            assert {a, b} == {0, 1}


def test_slot_released_when_body_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_lock, "LOCK_DIR", tmp_path)
    monkeypatch.setattr(gate_lock, "SLOTS", 1)
    with pytest.raises(RuntimeError):
        with gate_lock.gate_slot("a"):
            raise RuntimeError("gate blew up")
    with gate_lock.gate_slot("b", timeout=1):
        pass


@pytest.mark.parametrize("raw,expected", [("0", 1), ("-3", 1), ("abc", 3), ("", 3), ("4", 4), ("1", 1)])
def test_slots_env_is_validated(monkeypatch, raw, expected):
    monkeypatch.setattr(gate_lock, "_auto_slots", lambda: (3, "auto"))
    monkeypatch.setenv("PSRW_GATE_SLOTS", raw)
    assert gate_lock._slots_from_env() == expected


def _real_linux(monkeypatch, *, booted=False, load=2.0, ncpu=4):
    monkeypatch.setattr(gate_lock, "_auto_slots", REAL_AUTO_SLOTS)
    monkeypatch.delenv("PSRW_GATE_SLOTS", raising=False)
    monkeypatch.setattr(gate_lock, "_simulator_booted", lambda: booted)
    monkeypatch.setattr(gate_lock, "_memory_pressured", REAL_MEMORY_PRESSURED)
    monkeypatch.setattr(gate_lock.sys, "platform", "linux")
    monkeypatch.setattr(gate_lock.os, "getloadavg", lambda: (load, load, load))
    monkeypatch.setattr(gate_lock.os, "cpu_count", lambda: ncpu)
    monkeypatch.setattr(gate_lock, "_announced", False)


@pytest.mark.parametrize("booted,load,expected", [
    (True, 1.0, 1),
    (False, 8.0, 1),
    (False, 7.9, 2),
    (True, 8.0, 1),
])
def test_linux_auto_slots_follow_simulator_and_load(monkeypatch, capsys, booted, load, expected):
    _real_linux(monkeypatch, booted=booted, load=load, ncpu=4)
    assert gate_lock._slots_from_env() == expected
    assert gate_lock._slots_from_env() == expected
    err = capsys.readouterr().err
    assert err.count("[gate-lock]") == 1, "the choice must be printed exactly once"
    assert f"{expected} gate slot(s)" in err


def test_linux_explicit_env_honored_when_load_healthy_regardless_of_swap(monkeypatch, capsys, tmp_path):
    # Even if /proc/meminfo reports 99% swap used, Linux slot gating ignores swap.
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nSwapTotal: 1000 kB\nSwapFree: 10 kB\n")
    real_path = gate_lock.Path
    monkeypatch.setattr(gate_lock, "Path", lambda p: meminfo if p == "/proc/meminfo" else real_path(p))
    _real_linux(monkeypatch, booted=False, load=2.0, ncpu=4)
    assert gate_lock._slots_from_env() == 2
    monkeypatch.setenv("PSRW_GATE_SLOTS", "3")
    monkeypatch.setattr(gate_lock, "_announced", False)
    assert gate_lock._slots_from_env() == 3
    assert "clamped" not in capsys.readouterr().err


def test_linux_high_load_clamps_explicit_env_to_one(monkeypatch, capsys):
    _real_linux(monkeypatch, booted=False, load=9.0, ncpu=4)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "4")
    assert gate_lock._slots_from_env() == 1
    err = capsys.readouterr().err
    assert "load=9.0/4" in err
    assert "clamped from PSRW_GATE_SLOTS=4" in err


def test_booted_simulator_is_detected(monkeypatch):
    out = "== Devices ==\n-- iOS 26.5 --\n    iPhone 17 (ABC-123) (Booted)\n"
    monkeypatch.setattr(gate_lock.shutil, "which", lambda _: "/usr/bin/xcrun")
    monkeypatch.setattr(gate_lock.subprocess, "run",
                        lambda *a, **k: gate_lock.subprocess.CompletedProcess(a, 0, out, ""))
    assert gate_lock._simulator_booted() is True


def test_no_xcrun_means_no_simulator(monkeypatch):
    monkeypatch.setattr(gate_lock.shutil, "which", lambda _: None)
    assert gate_lock._simulator_booted() is False


def test_invalid_env_is_named_in_the_announcement(monkeypatch, capsys):
    _real_linux(monkeypatch, booted=False, load=1.0, ncpu=4)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "two")
    assert gate_lock._slots_from_env() == 2
    assert "ignored invalid PSRW_GATE_SLOTS='two'" in capsys.readouterr().err


def _fake_mac(monkeypatch, *, level="1", free=40, load=3.0):
    def run(argv, **kwargs):
        cmd = " ".join(argv)
        assert kwargs.get("timeout") == 5
        assert "vm.swapusage" not in cmd, "swap telemetry must not be queried or used for slot gating"
        out = {"kern.memorystatus_vm_pressure_level": f"{level}\n",
               "memory_pressure": f"The system has 38654705664.\nSystem-wide memory free percentage: {free}%\n"}
        key = next(k for k in out if k in cmd)
        return gate_lock.subprocess.CompletedProcess(argv, 0, out[key], "")

    monkeypatch.setattr(gate_lock, "_auto_slots", REAL_AUTO_SLOTS)
    monkeypatch.setattr(gate_lock, "_memory_pressured", REAL_MEMORY_PRESSURED)
    monkeypatch.setattr(gate_lock, "_simulator_booted", lambda: False)
    monkeypatch.setattr(gate_lock.sys, "platform", "darwin")
    monkeypatch.setattr(gate_lock.subprocess, "run", run)
    monkeypatch.setattr(gate_lock.os, "getloadavg", lambda: (load, load, load))
    monkeypatch.setattr(gate_lock.os, "cpu_count", lambda: 14)
    monkeypatch.setattr(gate_lock, "_announced", False)


def _slots(monkeypatch, env):
    if env is None:
        monkeypatch.delenv("PSRW_GATE_SLOTS", raising=False)
    else:
        monkeypatch.setenv("PSRW_GATE_SLOTS", env)
    monkeypatch.setattr(gate_lock, "_announced", False)
    return gate_lock._slots_from_env()


@pytest.mark.parametrize("override,signal", [
    ({"level": "4"}, "vm_pressure_level=4"),
    ({"free": 14}, "free=14%"),
    ({"free": 19}, "free=19%"),
    ({"load": 30.2}, "load=30.2/14"),
    ({"load": 28.0}, "load=28.0/14"),
])
def test_each_macos_signal_clamps_auto_and_explicit_env(monkeypatch, capsys, override, signal):
    _fake_mac(monkeypatch, **override)
    assert _slots(monkeypatch, None) == 1
    assert _slots(monkeypatch, "2") == 1
    err = capsys.readouterr().err
    assert f"memory pressure: {signal}" in err
    assert "clamped from PSRW_GATE_SLOTS=2" in err


def test_healthy_mac_allows_two_slots_without_swap_check(monkeypatch, capsys):
    _fake_mac(monkeypatch, free=20, load=27.9)
    assert _slots(monkeypatch, None) == 2
    assert _slots(monkeypatch, "2") == 2
    err = capsys.readouterr().err
    assert "no booted simulator, vm_pressure_level=1, free=20%, load=27.9/14" in err
    assert "clamped" not in err


def test_macos_warn_level_does_not_clamp_to_one(monkeypatch, capsys):
    _fake_mac(monkeypatch, level="2", free=35, load=10.0)
    assert _slots(monkeypatch, None) == 2
    assert _slots(monkeypatch, "2") == 2
    err = capsys.readouterr().err
    assert "clamped" not in err


@pytest.mark.parametrize("fail,exc", [
    ("kern.memorystatus_vm_pressure_level", OSError("no sysctl")),
    ("memory_pressure", gate_lock.subprocess.TimeoutExpired("memory_pressure", 5)),
])
def test_unreadable_macos_telemetry_fails_closed(monkeypatch, capsys, fail, exc):
    _fake_mac(monkeypatch)
    real_run = gate_lock.subprocess.run

    def run(argv, **kwargs):
        if fail in " ".join(argv):
            raise exc
        return real_run(argv, **kwargs)

    monkeypatch.setattr(gate_lock.subprocess, "run", run)
    assert _slots(monkeypatch, None) == 1
    assert _slots(monkeypatch, "2") == 1
    assert "failing closed" in capsys.readouterr().err


@pytest.mark.parametrize("override", [
    {"level": "warn"},
    {"free": "unknown"},
])
def test_unparseable_macos_telemetry_fails_closed(monkeypatch, override):
    _fake_mac(monkeypatch, **override)
    pressured, reason = gate_lock._memory_pressured()
    assert pressured is True
    assert "failing closed" in reason


def test_nonzero_exit_and_unreadable_loadavg_fail_closed(monkeypatch):
    _fake_mac(monkeypatch)
    monkeypatch.setattr(gate_lock.subprocess, "run",
                        lambda argv, **k: gate_lock.subprocess.CompletedProcess(argv, 1, "2\n", ""))
    assert gate_lock._memory_pressured()[0] is True
    _fake_mac(monkeypatch)

    def no_load():
        raise OSError("no loadavg")

    monkeypatch.setattr(gate_lock.os, "getloadavg", no_load)
    pressured, reason = gate_lock._memory_pressured()
    assert pressured is True and "loadavg" in reason


def test_telemetry_falls_back_to_absolute_paths_off_path(monkeypatch):
    seen = []
    _fake_mac(monkeypatch)
    real_run = gate_lock.subprocess.run
    monkeypatch.setattr(gate_lock.shutil, "which", lambda _: None)
    monkeypatch.setattr(gate_lock.subprocess, "run", lambda argv, **k: seen.append(argv[0]) or real_run(argv, **k))
    assert gate_lock._memory_pressured()[0] is False
    assert set(seen) == {"/usr/sbin/sysctl", "/usr/bin/memory_pressure"}


def test_broken_binary_on_path_falls_back_to_absolute_path(monkeypatch):
    _fake_mac(monkeypatch)
    real_run = gate_lock.subprocess.run
    monkeypatch.setattr(gate_lock.shutil, "which", lambda name: f"/opt/shim/{name}")

    def run(argv, **kwargs):
        if argv[0].startswith("/opt/shim/"):
            raise OSError("broken shim")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(gate_lock.subprocess, "run", run)
    monkeypatch.delenv("PSRW_GATE_SLOTS", raising=False)
    assert gate_lock._slots_from_env() == 2
