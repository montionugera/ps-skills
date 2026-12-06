"""Unit tests for bin/psrw-gate-exec cross-repo gate lock wrapper."""

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "psrw-gate-exec"


def _base_env(lock_dir: Path, **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PSRW_GATE_SLOTS", None)
    env.pop("PSRW_GATE_LOCK_TIMEOUT", None)
    env["PSRW_GATE_LOCK_DIR"] = str(lock_dir)
    env.update(extra)
    return env


def test_executable_exists_and_shows_help(tmp_path: Path) -> None:
    assert BIN.is_file(), f"missing {BIN}"
    assert os.access(BIN, os.X_OK), f"not executable: {BIN}"
    res = subprocess.run(
        [str(BIN), "--help"],
        env=_base_env(tmp_path / "locks"),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "psrw-gate-exec" in res.stdout
    assert "--" in res.stdout


def test_executes_command_and_propagates_exit_codes(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    ok = subprocess.run(
        [str(BIN), "unit-ok", "--", sys.executable, "-c", "print('hello-gate')"],
        env=_base_env(lock_dir, PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.strip() == "hello-gate"

    fail = subprocess.run(
        [str(BIN), "unit-fail", "--", sys.executable, "-c", "import sys; sys.exit(42)"],
        env=_base_env(lock_dir, PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert fail.returncode == 42


def test_passes_child_flags_verbatim_after_separator(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    res = subprocess.run(
        [str(BIN), "flag-pass", "--", sys.executable, "-c", "import sys; print(' '.join(sys.argv[1:]))", "--help", "-v"],
        env=_base_env(lock_dir, PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "--help -v"


def test_acquires_gate_slot_with_label_and_blocks_second_holder(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir(parents=True)

    probe = subprocess.run(
        [
            str(BIN),
            "playwright-e2e",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; print((Path({str(lock_dir)!r}) / 'slot0.lock').read_text().strip())",
        ],
        env=_base_env(lock_dir, PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0, probe.stderr
    assert "playwright-e2e" in probe.stdout

    slot0 = lock_dir / "slot0.lock"
    fd = os.open(slot0, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, b"99999 existing-holder\n")
        blocked = subprocess.run(
            [str(BIN), "blender-render", "--", sys.executable, "-c", "print('should-not-run')"],
            env=_base_env(lock_dir, PSRW_GATE_SLOTS="1", PSRW_GATE_LOCK_TIMEOUT="0.2"),
            capture_output=True,
            text=True,
        )
        assert blocked.returncode != 0
        assert "should-not-run" not in blocked.stdout
        assert "existing-holder" in blocked.stderr
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_invalid_usage_exits_2(tmp_path: Path) -> None:
    env = _base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1")
    for argv in (
        [],
        ["only-label"],
        ["--", "echo", "hi"],
        ["label", "--"],
        ["label", "extra", "--", "echo", "hi"],
    ):
        res = subprocess.run([str(BIN), *argv], env=env, capture_output=True, text=True)
        assert res.returncode == 2, f"argv={argv!r} -> rc={res.returncode}"
        assert res.stderr.strip()


def test_missing_command_exits_127(tmp_path: Path) -> None:
    res = subprocess.run(
        [str(BIN), "missing-cmd", "--", "definitely-nonexistent-binary-psrw-test"],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 127
    assert res.stderr.strip()


def test_non_executable_command_exits_126_and_signal_exits_128_plus_sig(tmp_path: Path) -> None:
    non_exec = tmp_path / "not-exec.sh"
    non_exec.write_text("#!/bin/sh\nexit 0\n")
    non_exec.chmod(0o644)

    res_126 = subprocess.run(
        [str(BIN), "non-exec", "--", str(non_exec)],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert res_126.returncode == 126
    assert res_126.stderr.strip()

    res_sig = subprocess.run(
        [str(BIN), "sigkill", "--", sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert res_sig.returncode == 128 + 15


def test_copied_binary_resolves_gate_lock_via_claude_home(tmp_path: Path) -> None:
    copied_bin = tmp_path / "copied" / "psrw-gate-exec"
    copied_bin.parent.mkdir(parents=True)
    shutil.copy2(BIN, copied_bin)
    copied_bin.chmod(0o755)

    claude_home = tmp_path / "claude_home"
    claude_home.mkdir()
    (claude_home / "ps-release-workflow").symlink_to(REPO / "engine" / "ps-release-workflow")

    res = subprocess.run(
        [str(copied_bin), "copied-check", "--", sys.executable, "-c", "print('copied-ok')"],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1", CLAUDE_HOME=str(claude_home)),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "copied-ok"

    home = tmp_path / "home_fallback"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "ps-release-workflow").symlink_to(REPO / "engine" / "ps-release-workflow")
    res_empty = subprocess.run(
        [str(copied_bin), "empty-claude-home", "--", sys.executable, "-c", "print('fallback-ok')"],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1", HOME=str(home), CLAUDE_HOME=""),
        capture_output=True,
        text=True,
    )
    assert res_empty.returncode == 0, res_empty.stderr
    assert res_empty.stdout.strip() == "fallback-ok"


def test_reaps_lingering_background_daemons_in_child_process_group(tmp_path: Path) -> None:
    import time

    pid_file = tmp_path / "daemon.pid"
    script = tmp_path / "spawn_orphan.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"{sys.executable} -c 'import time; time.sleep(60)' </dev/null >/dev/null 2>&1 &\n"
        f"echo $! > {pid_file}\n"
        "exit 0\n"
    )
    script.chmod(0o755)

    res = subprocess.run(
        [str(BIN), "pgid-reap", "--", str(script)],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1"),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    daemon_pid = int(pid_file.read_text().strip())

    # Background daemon must be dead right after psrw-gate-exec returns
    alive = True
    for _ in range(20):
        try:
            os.kill(daemon_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"leaked background daemon PID {daemon_pid} survived psrw-gate-exec exit"


def test_sigterm_reaps_stubborn_child_process_group(tmp_path: Path) -> None:
    import signal
    import time

    pid_file = tmp_path / "stubborn.pid"
    script = tmp_path / "spawn_stubborn.py"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )

    proc = subprocess.Popen(
        [str(BIN), "pgid-sigterm", "--", sys.executable, str(script)],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(60):
            if pid_file.is_file() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        assert pid_file.is_file(), "stubborn child never wrote pid"
        child_pid = int(pid_file.read_text().strip())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    alive = True
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"stubborn SIGTERM-ignoring child PID {child_pid} survived SIGKILL teardown"
