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
    for var in ("PSRW_GATE_SLOTS", "PSRW_GATE_LOCK_TIMEOUT", "PSRW_GATE_LIGHT_SLOTS", "PSRW_GATE_HELD"):
        env.pop(var, None)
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


def _load_module():
    from importlib.machinery import SourceFileLoader

    return SourceFileLoader("psrw_gate_exec", str(BIN)).load_module()


def _sccache_env(monkeypatch, tmp_path: Path, *, root: bool, fake: bool, opt_out: bool = False):
    mod = _load_module()
    mod._load_gate_slot()
    from lib import sccache_env

    cache_root = tmp_path / "cache"
    if root:
        cache_root.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_path = bindir / "sccache"
    if fake:
        fake_path.write_text("#!/bin/sh\n")
        fake_path.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("RUSTC_WRAPPER", raising=False)
    monkeypatch.delenv("SCCACHE_DIR", raising=False)
    if opt_out:
        monkeypatch.setenv("PSRW_NO_SCCACHE", "1")
    else:
        monkeypatch.delenv("PSRW_NO_SCCACHE", raising=False)
    monkeypatch.setattr(
        sccache_env.apply_sccache_env, "__kwdefaults__", {"cache_root": cache_root}
    )
    return mod._child_env(), cache_root, fake_path


def test_child_env_injects_sccache_when_available(tmp_path: Path, monkeypatch) -> None:
    env, cache_root, fake_path = _sccache_env(monkeypatch, tmp_path, root=True, fake=True)
    assert env["RUSTC_WRAPPER"] == str(fake_path)
    assert env["SCCACHE_DIR"] == str(cache_root / "sccache")


def test_child_env_clean_when_cache_root_missing(tmp_path: Path, monkeypatch) -> None:
    env, _, _ = _sccache_env(monkeypatch, tmp_path, root=False, fake=True)
    assert "RUSTC_WRAPPER" not in env and "SCCACHE_DIR" not in env


def test_child_env_clean_when_sccache_absent(tmp_path: Path, monkeypatch) -> None:
    env, _, _ = _sccache_env(monkeypatch, tmp_path, root=True, fake=False)
    assert "RUSTC_WRAPPER" not in env and "SCCACHE_DIR" not in env


def test_child_env_clean_when_opted_out(tmp_path: Path, monkeypatch) -> None:
    env, _, _ = _sccache_env(monkeypatch, tmp_path, root=True, fake=True, opt_out=True)
    assert "RUSTC_WRAPPER" not in env and "SCCACHE_DIR" not in env


def test_binary_opt_out_leaves_child_env_clean(tmp_path: Path) -> None:
    env = _base_env(tmp_path / "locks", PSRW_NO_SCCACHE="1", PSRW_GATE_SLOTS="1")
    env.pop("RUSTC_WRAPPER", None)
    res = subprocess.run(
        [str(BIN), "unit-nosccache", "--", sys.executable, "-c",
         "import os; print(os.environ.get('RUSTC_WRAPPER',''))"],
        env=env, capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == ""


def test_nested_gate_exec_shares_the_outer_slot(tmp_path: Path) -> None:
    res = subprocess.run(
        [str(BIN), "outer", "--", str(BIN), "inner", "--", sys.executable, "-c", "print('ran')"],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1", PSRW_GATE_LOCK_TIMEOUT="2"),
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "ran"
    assert "inner: already inside gate slot slot0.lock" in res.stderr


def test_gate_exec_below_a_shell_step_does_not_reuse_and_cannot_wait_for_its_own_outer_slot(tmp_path: Path) -> None:
    import time

    step = f"import subprocess, sys\nsys.exit(subprocess.run([{str(BIN)!r}, 'inner', '--', sys.executable, '-c', 'print(1)']).returncode)\n"
    started = time.monotonic()
    res = subprocess.run(
        [str(BIN), "outer", "--", sys.executable, "-c", step],
        env=_base_env(tmp_path / "locks", PSRW_GATE_SLOTS="1", PSRW_GATE_LOCK_TIMEOUT="30"),
        capture_output=True, text=True, timeout=60,
    )
    assert time.monotonic() - started < 20
    assert res.returncode == 1, res.stderr
    assert "ERROR: no heavy gate slot is free for 'inner', and a command inside gate slot slot0.lock" in res.stderr
    assert "never waits for another one" in res.stderr
    assert "already inside" not in res.stderr
    assert res.stdout == ""


def test_holder_record_keeps_argv0_only(tmp_path: Path) -> None:
    import json

    lock_dir = tmp_path / "locks"
    res = subprocess.run(
        [str(BIN), "render", "--", sys.executable, "-c",
         f"from pathlib import Path; print((Path({str(lock_dir)!r}) / 'slot0.lock').read_text())", "--token=SECRET"],
        env=_base_env(lock_dir, PSRW_GATE_SLOTS="1"), capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    rec = json.loads(res.stdout)
    assert (rec["label"], rec["gate"], rec["cmd"], rec["weight"]) == ("render", "exec", Path(sys.executable).name, "heavy")
    assert "SECRET" not in res.stdout


def test_psrw_verbs_refuse_to_start_inside_a_gate_slot(tmp_path: Path) -> None:
    scripts = REPO / "engine" / "ps-release-workflow" / "scripts"
    for script, verb in (("ship_current_work_to_release.py", "ship"), ("sync_main.py", "sync-main"),
                         ("promote_release.py", "promote")):
        res = subprocess.run(
            [str(BIN), "outer", "--", sys.executable, str(scripts / script)],
            env=_base_env(tmp_path / "locks"), cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )
        assert res.returncode == 1, res.stderr
        assert f"ERROR: psrw {verb} cannot run inside gate slot slot0.lock" in res.stderr
