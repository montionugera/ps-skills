import threading

import pytest

from lib import gate_lock

REAL_AUTO_SLOTS = gate_lock._auto_slots
REAL_SWAP_USED_FRACTION = gate_lock._swap_used_fraction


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


def _real_auto(monkeypatch, *, booted, swap):
    monkeypatch.setattr(gate_lock, "_auto_slots", REAL_AUTO_SLOTS)
    monkeypatch.delenv("PSRW_GATE_SLOTS", raising=False)
    monkeypatch.setattr(gate_lock, "_simulator_booted", lambda: booted)
    monkeypatch.setattr(gate_lock, "_swap_used_fraction", lambda: swap)
    monkeypatch.setattr(gate_lock, "_announced", False)


@pytest.mark.parametrize("booted,swap,expected", [
    (True, 0.1, 1),
    (False, 0.71, 1),
    (False, 0.70, 2),
    (False, None, 2),
    (True, None, 1),
])
def test_auto_slots_follow_memory_pressure(monkeypatch, capsys, booted, swap, expected):
    _real_auto(monkeypatch, booted=booted, swap=swap)
    assert gate_lock._slots_from_env() == expected
    assert gate_lock._slots_from_env() == expected
    err = capsys.readouterr().err
    assert err.count("[gate-lock]") == 1, "the choice must be printed exactly once"
    assert f"{expected} gate slot(s)" in err


def test_explicit_env_beats_memory_pressure_below_critical_swap(monkeypatch, capsys):
    _real_auto(monkeypatch, booted=True, swap=0.80)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "2")
    assert gate_lock._slots_from_env() == 2
    assert "PSRW_GATE_SLOTS" in capsys.readouterr().err


def test_critical_swap_clamps_explicit_env_to_one(monkeypatch, capsys):
    _real_auto(monkeypatch, booted=False, swap=0.90)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "2")
    assert gate_lock.SWAP_CRITICAL == pytest.approx(0.85)
    assert gate_lock._slots_from_env() == 1
    err = capsys.readouterr().err
    assert "[gate-lock] 1 gate slot(s): swap 90% used (> 85%, clamped from PSRW_GATE_SLOTS=2)" in err


def test_explicit_env_honored_when_swap_is_low_or_at_boundary(monkeypatch, capsys):
    for swap in (0.60, 0.85, None):
        _real_auto(monkeypatch, booted=False, swap=swap)
        monkeypatch.setenv("PSRW_GATE_SLOTS", "2")
        assert gate_lock._slots_from_env() == 2
        assert "PSRW_GATE_SLOTS" in capsys.readouterr().err


def test_unset_env_auto_throttles_above_swap_pressure(monkeypatch, capsys):
    _real_auto(monkeypatch, booted=False, swap=0.75)
    assert gate_lock._slots_from_env() == 1
    assert "swap 75% used" in capsys.readouterr().err


def test_critical_swap_clamps_higher_explicit_env_value(monkeypatch, capsys):
    _real_auto(monkeypatch, booted=False, swap=0.96)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "4")
    assert gate_lock._slots_from_env() == 1
    err = capsys.readouterr().err
    assert "[gate-lock] 1 gate slot(s): swap 96% used (> 85%, clamped from PSRW_GATE_SLOTS=4)" in err


def test_macos_swapusage_is_parsed(monkeypatch):
    out = "total = 10240.00M  used = 9137.56M  free = 1102.44M  (encrypted)\n"
    monkeypatch.setattr(gate_lock, "_swap_used_fraction", REAL_SWAP_USED_FRACTION)
    monkeypatch.setattr(gate_lock.sys, "platform", "darwin")
    monkeypatch.setattr(gate_lock.subprocess, "run",
                        lambda *a, **k: gate_lock.subprocess.CompletedProcess(a, 0, out, ""))
    assert gate_lock._swap_used_fraction() == pytest.approx(9137.56 / 10240.0)


def test_macos_zero_swap_is_unknown(monkeypatch):
    out = "total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)\n"
    monkeypatch.setattr(gate_lock, "_swap_used_fraction", REAL_SWAP_USED_FRACTION)
    monkeypatch.setattr(gate_lock.sys, "platform", "darwin")
    monkeypatch.setattr(gate_lock.subprocess, "run",
                        lambda *a, **k: gate_lock.subprocess.CompletedProcess(a, 0, out, ""))
    assert gate_lock._swap_used_fraction() is None


def test_linux_meminfo_swap_is_parsed(monkeypatch, tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nSwapTotal:   1000 kB\nSwapFree:     200 kB\n")
    real_path = gate_lock.Path
    monkeypatch.setattr(gate_lock, "_swap_used_fraction", REAL_SWAP_USED_FRACTION)
    monkeypatch.setattr(gate_lock.sys, "platform", "linux")
    monkeypatch.setattr(gate_lock, "Path", lambda p: meminfo if p == "/proc/meminfo" else real_path(p))
    assert gate_lock._swap_used_fraction() == pytest.approx(0.8)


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
    _real_auto(monkeypatch, booted=False, swap=0.1)
    monkeypatch.setenv("PSRW_GATE_SLOTS", "two")
    assert gate_lock._slots_from_env() == 2
    assert "ignored invalid PSRW_GATE_SLOTS='two'" in capsys.readouterr().err
