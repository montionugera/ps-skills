"""Focused checks for top-level command installation."""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def _main_repo(repo: Path) -> Path:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        common = Path(proc.stdout.strip())
        if common.name == ".git" and common.parent.is_dir():
            return common.parent.resolve()
    return repo.resolve()


MAIN_REPO = _main_repo(REPO)


def _ensure_launchctl_stub(home: Path) -> Path:
    stub_dir = home / ".test-stub-bin"
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / "launchctl"
    if not stub.exists():
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    return stub_dir


def run_install(
    home: Path,
    *args: str,
    path_prefix: str = "",
    script: Path | None = None,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    path_override: str | None = None,
) -> subprocess.CompletedProcess[str]:
    stub_dir = _ensure_launchctl_stub(home)
    path_parts = [p for p in (path_prefix, str(stub_dir), "/usr/bin", "/bin") if p]
    env = os.environ.copy()
    env.pop("VAULT_ROOT", None)
    env.update(
        HOME=str(home),
        CLAUDE_HOME=str(home / ".claude"),
        AGENTS_HOME=str(home / ".agents"),
        GEMINI_HOME=str(home / ".gemini" / "config"),
        CODEX_HOME=str(home / ".codex"),
        CURSOR_HOME=str(home / ".cursor"),
        BIN_HOME=str(home / ".local" / "bin"),
        PATH=path_override if path_override is not None else ":".join(path_parts),
        CI="true",
    )
    if extra_env:
        env.update(extra_env)
    install_script = script or (REPO / "install.sh")
    return subprocess.run(
        ["bash", str(install_script), *args],
        cwd=cwd or install_script.parent,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_installer_links_ps_work(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    result = run_install(home)

    assert result.returncode == 0, result.stderr
    installed = home / ".local" / "bin" / "ps-work"
    assert installed.is_symlink()
    assert installed.resolve() == (MAIN_REPO / "bin" / "ps-work").resolve()
    assert os.access(installed, os.X_OK)
    command = subprocess.run([str(installed), "--help"], capture_output=True, text=True)
    assert command.returncode == 0, command.stderr
    for agent_dir in (".claude", ".gemini/config", ".codex", ".cursor"):
        handoff_link = home / agent_dir / "skills" / "handoff"
        assert handoff_link.is_symlink(), f"missing symlink: {handoff_link}"
        assert handoff_link.resolve() == (MAIN_REPO / "skills" / "handoff").resolve()


def test_installer_links_psrw_gate_exec_and_respects_force(tmp_path: Path) -> None:
    repo = _make_throwaway_repo(tmp_path, include_schedule=False)
    home = tmp_path / "home"
    installed = home / ".local" / "bin" / "psrw-gate-exec"
    installed.parent.mkdir(parents=True)
    foreign = tmp_path / "foreign-gate-exec"
    foreign.write_text("foreign\n")
    installed.symlink_to(foreign)

    preserved = run_install(home, script=repo / "install.sh", cwd=repo)
    assert preserved.returncode == 0, preserved.stderr
    assert installed.resolve() == foreign.resolve()

    replaced = run_install(home, "--force", script=repo / "install.sh", cwd=repo)
    assert replaced.returncode == 0, replaced.stderr
    assert installed.is_symlink()
    assert installed.resolve() == (repo / "bin" / "psrw-gate-exec").resolve()
    assert os.access(installed, os.X_OK)


def test_installer_replaces_foreign_ps_work_only_with_force(tmp_path: Path) -> None:
    home = tmp_path / "home"
    installed = home / ".local" / "bin" / "ps-work"
    installed.parent.mkdir(parents=True)
    foreign = tmp_path / "foreign-command"
    foreign.write_text("foreign\n")
    installed.symlink_to(foreign)

    preserved = run_install(home)
    assert preserved.returncode == 0, preserved.stderr
    assert installed.resolve() == foreign.resolve()

    replaced = run_install(home, "--force")
    assert replaced.returncode == 0, replaced.stderr
    assert installed.is_symlink()
    assert installed.resolve() == (MAIN_REPO / "bin" / "ps-work").resolve()
    assert os.access(installed, os.X_OK)


def test_installer_keeps_t3_antigravity_sessions_hook_free(tmp_path: Path) -> None:
    # AGY harness bug: with any hook registered, killing a background task can
    # kill the T3 session for good (see install.sh comment).
    fresh = tmp_path / ".t3/userdata/providers/antigravity/fresh/config"
    old = tmp_path / ".t3/userdata/providers/antigravity/old/config"
    fresh.mkdir(parents=True)
    old.mkdir(parents=True)
    (old / "hooks.json").write_text('{"auto-handoff": {}}')

    result = run_install(tmp_path)

    assert result.returncode == 0, result.stderr
    assert not (fresh / "hooks.json").exists()
    assert not (old / "hooks.json").exists()
    assert (old / "hooks.json.disabled-agy-cancel-race").read_text() == '{"auto-handoff": {}}'


FAKE_GO = """#!/bin/sh
while [ "$1" != "-o" ]; do shift; done
printf '#!/bin/sh\\nexit %s\\n' "$FAKE_ENGINE_EXIT" > "$2"
chmod +x "$2"
"""


class TestEngineInstallGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.installed = self.home / ".local" / "bin" / "vault-engine"
        self.installed.parent.mkdir(parents=True)
        self.installed.write_text("#!/bin/sh\nexit 0\n# previous\n")
        self.before = self.installed.read_bytes()
        fake = root / "fakebin"
        fake.mkdir()
        (fake / "go").write_text(FAKE_GO)
        (fake / "go").chmod(0o755)
        self.fake = str(fake)

    def install(self, engine_exit: str) -> subprocess.CompletedProcess[str]:
        os.environ["FAKE_ENGINE_EXIT"] = engine_exit
        self.addCleanup(os.environ.pop, "FAKE_ENGINE_EXIT", None)
        return run_install(self.home, path_prefix=self.fake)

    def test_engine_failing_context_keeps_the_installed_binary(self):
        result = self.install("3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.installed.read_bytes(), self.before)
        self.assertIn("vault-engine: the new build fails", result.stdout)

    def test_engine_passing_context_is_installed(self):
        result = self.install("0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.installed.read_bytes(), self.before)
        self.assertNotIn("keeping the installed binary", result.stdout)


def _make_throwaway_repo(root: Path, include_schedule: bool = True) -> Path:
    repo = root / "ps-skills"
    (repo / "skills" / "demo-skill" / "hooks").mkdir(parents=True)
    (repo / "skills" / "demo-skill" / "SKILL.md").write_text("---\nname: demo-skill\n---\n")
    (repo / "skills" / "demo-skill" / "hooks" / "vault-recall.py").write_text("#!/usr/bin/env python3\n")
    (repo / "engine" / "ps-release-workflow" / "bin").mkdir(parents=True)
    (repo / "engine" / "ps-release-workflow" / "bin" / "psrw").write_text("#!/bin/sh\nexit 0\n")
    (repo / "engine" / "ps-release-workflow" / "bin" / "psrw").chmod(0o755)
    (repo / "bin").mkdir(parents=True)
    for name in (
        "ps-skills-sync",
        "ps-work",
        "psrw-gate-exec",
        "mesh",
        "mesh-run",
        "dispatch-agy-worker",
        "dispatch-codex-worker",
        "dispatch-cursor-worker",
        "dispatch-worker",
        "dispatch-thinker",
        "jev-gate",
        "vault-distill",
        "ps-skills-doctor",
        "ps-plugin-bridge",
        "sync-agent-rules",
        "ratchet",
        "gh-repo-runner",
    ):
        p = repo / "bin" / name
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    shutil.copy2(REPO / "install.sh", repo / "install.sh")
    if include_schedule and (REPO / "bin" / "install-schedule.sh").exists():
        shutil.copy2(REPO / "bin" / "install-schedule.sh", repo / "bin" / "install-schedule.sh")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, env=env, check=True, capture_output=True)
    return repo


def _add_worktree(repo: Path, rel_path: str, branch: str) -> Path:
    wt = repo / rel_path
    wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(wt)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return wt


def test_installer_from_worktree_links_to_main_checkout(tmp_path: Path) -> None:
    repo = _make_throwaway_repo(tmp_path, include_schedule=False)
    wt = _add_worktree(repo, ".claude/worktrees/F-999-demo", "feat/F-999")
    home = tmp_path / "home"
    home.mkdir()

    result = run_install(home, script=wt / "install.sh", cwd=wt)

    assert result.returncode == 0, result.stderr
    assert "main checkout" in result.stdout
    for link_path, expected in [
        (home / ".local" / "bin" / "vault-distill", repo / "bin" / "vault-distill"),
        (home / ".local" / "bin" / "psrw", repo / "engine" / "ps-release-workflow" / "bin" / "psrw"),
        (home / ".claude" / "hooks" / "vault-recall.py", repo / "skills" / "demo-skill" / "hooks" / "vault-recall.py"),
        (home / ".gemini" / "config" / "hooks" / "vault-recall.py", repo / "skills" / "demo-skill" / "hooks" / "vault-recall.py"),
        (home / ".claude" / "skills" / "demo-skill", repo / "skills" / "demo-skill"),
        (home / ".claude" / "ps-release-workflow", repo / "engine" / "ps-release-workflow"),
    ]:
        assert link_path.is_symlink(), f"missing symlink: {link_path}"
        assert link_path.resolve() == expected.resolve()
        assert ".claude/worktrees/" not in str(link_path.resolve())


def test_installer_skips_a_bin_the_main_checkout_does_not_have_yet(tmp_path: Path) -> None:
    repo = _make_throwaway_repo(tmp_path, include_schedule=False)
    (repo / "bin" / "gh-repo-runner").unlink()
    home = tmp_path / "home"
    home.mkdir()

    result = run_install(home, script=repo / "install.sh", cwd=repo)

    assert result.returncode == 0, result.stderr
    assert "skip (not in" in result.stderr and "gh-repo-runner" in result.stderr
    assert not (home / ".local" / "bin" / "gh-repo-runner").exists()
    assert (home / ".local" / "bin" / "vault-distill").is_symlink()


def test_installer_repoints_worktree_and_dangling_links_preserves_foreign(tmp_path: Path) -> None:
    repo = _make_throwaway_repo(tmp_path, include_schedule=False)
    release_wt = _add_worktree(repo, ".claude/worktrees/_release", "release/1.0")
    sibling_wt = _add_worktree(repo, "../ps-skills-sibling-wt", "feat/sibling")
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".claude" / "hooks").mkdir(parents=True)
    (home / ".gemini" / "config" / "hooks").mkdir(parents=True)

    wt_link = home / ".local" / "bin" / "vault-distill"
    wt_link.symlink_to(release_wt / "bin" / "vault-distill")

    sibling_wt_link = home / ".local" / "bin" / "mesh"
    sibling_wt_link.symlink_to(sibling_wt / "bin" / "mesh")

    dangling_ours = home / ".claude" / "hooks" / "vault-recall.py"
    dangling_ours.symlink_to(repo / ".claude" / "worktrees" / "vanished-wt" / "skills" / "demo-skill" / "hooks" / "vault-recall.py")

    other_repo_wt = tmp_path / "other-project" / ".claude" / "worktrees" / "F-1"
    (other_repo_wt / "bin").mkdir(parents=True)
    other_wt_target = other_repo_wt / "bin" / "ps-work"
    other_wt_target.write_text("#!/bin/sh\nexit 0\n")
    other_wt_target.chmod(0o755)
    other_wt_link = home / ".local" / "bin" / "ps-work"
    other_wt_link.symlink_to(other_wt_target)

    dangling_foreign = home / ".local" / "bin" / "ratchet"
    foreign_missing = tmp_path / "unrelated-project" / "missing-ratchet"
    dangling_foreign.symlink_to(foreign_missing)

    outside = tmp_path / "unrelated-outside-bin"
    outside.write_text("#!/bin/sh\nexit 0\n")
    outside.chmod(0o755)
    foreign_link = home / ".local" / "bin" / "jev-gate"
    foreign_link.symlink_to(outside)

    result = run_install(home, script=repo / "install.sh", cwd=repo)

    assert result.returncode == 0, result.stderr
    assert wt_link.resolve() == (repo / "bin" / "vault-distill").resolve()
    assert sibling_wt_link.resolve() == (repo / "bin" / "mesh").resolve()
    assert dangling_ours.resolve() == (repo / "skills" / "demo-skill" / "hooks" / "vault-recall.py").resolve()
    assert other_wt_link.is_symlink()
    assert other_wt_link.resolve() == other_wt_target.resolve()
    assert dangling_foreign.is_symlink()
    assert os.readlink(dangling_foreign) == str(foreign_missing)
    assert foreign_link.is_symlink()
    assert foreign_link.resolve() == outside.resolve()
    assert str(wt_link) in result.stdout
    assert str(sibling_wt_link) in result.stdout
    assert str(dangling_ours) in result.stdout
    assert "preserve (foreign symlink)" in result.stderr
    assert "preserve (dangling foreign symlink)" in result.stderr

    forced = run_install(home, "--force", script=repo / "install.sh", cwd=repo)
    assert forced.returncode == 0, forced.stderr
    assert other_wt_link.resolve() == (repo / "bin" / "ps-work").resolve()
    assert dangling_foreign.resolve() == (repo / "bin" / "ratchet").resolve()


def test_installer_ignores_exported_git_dir_and_requires_main_install_sh(tmp_path: Path) -> None:
    repo = _make_throwaway_repo(tmp_path, include_schedule=False)
    wt = _add_worktree(repo, ".claude/worktrees/F-998-gitdir", "feat/F-998")

    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main"], cwd=other_repo, env=git_env, check=True, capture_output=True)
    (other_repo / "README.md").write_text("other\n")
    subprocess.run(["git", "add", "."], cwd=other_repo, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=other_repo, env=git_env, check=True, capture_output=True)

    home = tmp_path / "home"
    home.mkdir()
    res = run_install(
        home,
        script=wt / "install.sh",
        cwd=wt,
        extra_env={
            "GIT_DIR": str(other_repo / ".git"),
            "GIT_COMMON_DIR": str(other_repo / ".git"),
            "GIT_WORK_TREE": str(other_repo),
        },
    )
    assert res.returncode == 0, res.stderr
    assert (home / ".local" / "bin" / "vault-distill").resolve() == (repo / "bin" / "vault-distill").resolve()

    (repo / "install.sh").unlink()
    home2 = tmp_path / "home2"
    home2.mkdir()
    res_fallback = run_install(home2, script=wt / "install.sh", cwd=wt)
    assert res_fallback.returncode == 0, res_fallback.stderr
    assert "falling back" in (res_fallback.stdout + res_fallback.stderr).lower()
    assert (home2 / ".local" / "bin" / "vault-distill").resolve() == (wt / "bin" / "vault-distill").resolve()


def _make_logging_launchctl(stub_dir: Path, log_file: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / "launchctl"
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'if [ "$1" = "print" ]; then\n'
        '  printf "\\tstate = waiting\\n\\tHour = 23\\n\\tMinute = 40\\n"\n'
        "fi\n"
        "exit 0\n"
    )
    stub.chmod(0o755)


def test_install_schedule_script_writes_valid_plist_with_stubbed_launchctl(tmp_path: Path) -> None:
    script = REPO / "bin" / "install-schedule.sh"
    assert script.is_file(), f"missing {script}"
    assert os.access(script, os.X_OK), f"not executable: {script}"
    syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    home = tmp_path / "home"
    home.mkdir()
    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    if not shutil.which("plutil"):
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text("#!/bin/sh\nexit 0\n")
        plutil_stub.chmod(0o755)

    env = {
        "HOME": str(home),
        "PATH": f"{stub_dir}:/usr/bin:/bin",
    }
    first = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr

    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
    assert plist.is_file()
    if shutil.which("plutil"):
        lint = subprocess.run(["plutil", "-lint", str(plist)], capture_output=True, text=True)
        assert lint.returncode == 0, lint.stdout + lint.stderr

    data = plistlib.loads(plist.read_bytes())
    assert data["Label"] == "local.vault-distill"
    assert data["ProgramArguments"] == [str(home / ".local" / "bin" / "vault-distill")]
    assert data["StartCalendarInterval"] == {"Hour": 23, "Minute": 40}

    calls = log_file.read_text().splitlines()
    assert any(c.startswith("bootout ") and "local.vault-distill" in c for c in calls), calls
    assert any(c.startswith("bootstrap ") and str(plist) in c for c in calls), calls
    assert any(c.startswith("print ") and "local.vault-distill" in c for c in calls), calls

    second = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert second.returncode == 0, second.stderr


def test_installer_runs_schedule_installer_when_plist_missing_or_broken(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        return
    repo = _make_throwaway_repo(tmp_path, include_schedule=True)
    home = tmp_path / "home"
    home.mkdir()
    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    if not shutil.which("plutil"):
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text("#!/bin/sh\nexit 0\n")
        plutil_stub.chmod(0o755)
    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"

    res1 = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res1.returncode == 0, res1.stderr
    assert plist.is_file()
    assert "bootstrap " in log_file.read_text()

    log_file.write_text("")
    res2 = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res2.returncode == 0, res2.stderr
    assert "bootstrap " not in log_file.read_text()

    for broken_payload in (
        '{"Hour":23,"Minute":40}',
        "not a plist at all <<<",
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict><key>ProgramArguments</key><array><string>/x</string></array></dict></plist>\n',
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict><key>Label</key><string>local.vault-distill</string></dict></plist>\n',
    ):
        plist.write_text(broken_payload)
        log_file.write_text("")
        res = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
        assert res.returncode == 0, res.stderr
        assert "bootstrap " in log_file.read_text(), f"did not repair payload: {broken_payload!r}"
        repaired = plistlib.loads(plist.read_bytes())
        assert repaired["Label"] == "local.vault-distill"
        assert repaired["ProgramArguments"] == [str(home / ".local" / "bin" / "vault-distill")]


def test_installer_leaves_unloaded_job_and_bad_program_to_the_doctor(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        return
    repo = _make_throwaway_repo(tmp_path, include_schedule=True)
    home = tmp_path / "home"
    home.mkdir()
    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    if not shutil.which("plutil"):
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text("#!/bin/sh\nexit 0\n")
        plutil_stub.chmod(0o755)
    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"

    res_init = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res_init.returncode == 0, res_init.stderr

    program_only = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        "  <key>Label</key><string>local.vault-distill</string>\n"
        f"  <key>Program</key><string>{home / '.local' / 'bin' / 'vault-distill'}</string>\n"
        "</dict></plist>\n"
    )
    plist.write_text(program_only)
    log_file.write_text("")
    res_program_key = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res_program_key.returncode == 0, res_program_key.stderr
    assert "bootstrap " not in log_file.read_text()

    unloaded_stub = stub_dir / "launchctl"
    unloaded_stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'if [ "$1" = "print" ]; then exit 113; fi\n'
        "exit 0\n"
    )
    unloaded_stub.chmod(0o755)
    log_file.write_text("")
    res_unloaded = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res_unloaded.returncode == 0, res_unloaded.stderr
    assert "bootstrap " not in log_file.read_text()

    _make_logging_launchctl(stub_dir, log_file)
    missing_prog = tmp_path / "does-not-exist"
    nonexec_prog = tmp_path / "not-executable"
    nonexec_prog.write_text("#!/bin/sh\nexit 0\n")
    nonexec_prog.chmod(0o644)
    for bad_prog in (missing_prog, nonexec_prog):
        plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            "  <key>Label</key><string>local.vault-distill</string>\n"
            f"  <key>ProgramArguments</key><array><string>{bad_prog}</string></array>\n"
            "</dict></plist>\n"
        )
        log_file.write_text("")
        res_bad = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
        assert res_bad.returncode == 0, res_bad.stderr
        assert "bootstrap " not in log_file.read_text(), f"reinstalled for a bad program it cannot fix: {bad_prog}"


def _make_restricted_bin(tmp_path: Path, name: str, exclude: set[str]) -> Path:
    rbin = tmp_path / name
    rbin.mkdir(parents=True, exist_ok=True)
    for cmd in (
        "sh",
        "bash",
        "env",
        "git",
        "dirname",
        "basename",
        "mkdir",
        "rm",
        "ln",
        "cp",
        "mv",
        "readlink",
        "uname",
        "id",
        "sed",
        "grep",
        "head",
        "tr",
        "cat",
        "date",
        "mktemp",
        "plutil",
        "python3",
        "chmod",
        "wc",
    ):
        if cmd in exclude:
            continue
        found = shutil.which(cmd)
        if found and not (rbin / cmd).exists():
            (rbin / cmd).symlink_to(found)
    return rbin


def test_install_schedule_respects_custom_homes_and_escapes_xml(tmp_path: Path) -> None:
    script = REPO / "bin" / "install-schedule.sh"
    home = tmp_path / "home&<1>"
    bin_home = tmp_path / "bin&<dir>"
    claude_home = tmp_path / "claude&<dir>"
    home.mkdir()
    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    if not shutil.which("plutil"):
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text("#!/bin/sh\nexit 0\n")
        plutil_stub.chmod(0o755)

    env = {
        "HOME": str(home),
        "BIN_HOME": str(bin_home),
        "CLAUDE_HOME": str(claude_home),
        "PATH": f"{stub_dir}:/usr/bin:/bin",
    }
    res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
    assert plist.is_file()
    if shutil.which("plutil"):
        lint = subprocess.run(["plutil", "-lint", str(plist)], capture_output=True, text=True)
        assert lint.returncode == 0, lint.stdout + lint.stderr
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"] == [str(bin_home / "vault-distill")]
    assert data["EnvironmentVariables"]["PATH"].startswith(f"{bin_home}:")
    assert data["StandardOutPath"] == str(claude_home / "logs" / "vault-distill.log")
    assert data["StandardErrorPath"] == str(claude_home / "logs" / "vault-distill.log")
    assert list(plist.parent.iterdir()) == [plist]


def test_install_schedule_keeps_existing_plist_on_plutil_failure(tmp_path: Path) -> None:
    script = REPO / "bin" / "install-schedule.sh"
    home = tmp_path / "home"
    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
    plist.parent.mkdir(parents=True)
    previous = "PREVIOUS_PLIST_SENTINEL\n"
    plist.write_text(previous)

    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    plutil_stub = stub_dir / "plutil"
    plutil_stub.write_text("#!/bin/sh\necho 'simulated lint failure' >&2\nexit 1\n")
    plutil_stub.chmod(0o755)

    env = {"HOME": str(home), "PATH": f"{stub_dir}:/usr/bin:/bin"}
    res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert plist.read_text() == previous
    assert not log_file.exists() or log_file.read_text() == ""
    assert list(plist.parent.iterdir()) == [plist]


def test_install_schedule_restores_previous_plist_on_bootstrap_failure(tmp_path: Path) -> None:
    script = REPO / "bin" / "install-schedule.sh"
    home = tmp_path / "home"
    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
    plist.parent.mkdir(parents=True)
    previous = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict>'
        "<key>Label</key><string>local.vault-distill</string>"
        "<key>ProgramArguments</key><array><string>/old/vault-distill</string></array>"
        "</dict></plist>\n"
    )
    plist.write_text(previous)

    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir(parents=True)
    log_file = tmp_path / "launchctl.log"
    count_file = tmp_path / "bootstrap.count"
    stub = stub_dir / "launchctl"
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'if [ "$1" = "bootstrap" ]; then\n'
        f'  if [ ! -f "{count_file}" ]; then\n'
        f'    echo 1 > "{count_file}"\n'
        '    echo "simulated bootstrap error" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "fi\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    if not shutil.which("plutil"):
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text("#!/bin/sh\nexit 0\n")
        plutil_stub.chmod(0o755)

    env = {"HOME": str(home), "PATH": f"{stub_dir}:/usr/bin:/bin"}
    res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "bootstrap" in res.stderr.lower()
    assert plist.read_text() == previous
    bootstrap_calls = [c for c in log_file.read_text().splitlines() if c.startswith("bootstrap ")]
    assert len(bootstrap_calls) == 2, bootstrap_calls
    assert list(plist.parent.iterdir()) == [plist]


def test_install_schedule_never_restores_a_broken_previous_plist(tmp_path: Path) -> None:
    script = REPO / "bin" / "install-schedule.sh"
    home = tmp_path / "home"
    plist = home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text('{"Hour":23,"Minute":40}')
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    (stub_dir / "launchctl").write_text('#!/bin/sh\nif [ "$1" = "bootstrap" ]; then exit 1; fi\nexit 0\n')
    (stub_dir / "launchctl").chmod(0o755)
    if not shutil.which("plutil", path="/usr/bin:/bin"):
        # Must really lint: an always-pass stub would accept the broken plist, back it up and restore it.
        plutil_stub = stub_dir / "plutil"
        plutil_stub.write_text(
            f"#!{sys.executable}\nimport plistlib, sys\n"
            "try:\n    plistlib.load(open(sys.argv[-1], 'rb'))\nexcept Exception:\n    sys.exit(1)\n"
        )
        plutil_stub.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{stub_dir}:/usr/bin:/bin"}
    res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "<key>Label</key>" in plist.read_text()
    assert list(plist.parent.iterdir()) == [plist]


def test_installer_schedule_failure_warns_runs_doctor_and_exits_nonzero(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        return
    repo = _make_throwaway_repo(tmp_path, include_schedule=True)
    (repo / "bin" / "install-schedule.sh").write_text("#!/bin/sh\necho 'boom' >&2\nexit 42\n")
    (repo / "bin" / "install-schedule.sh").chmod(0o755)
    (repo / "bin" / "ps-skills-doctor").write_text("#!/bin/sh\necho 'DOCTOR_RAN_OK'\nexit 0\n")
    (repo / "bin" / "ps-skills-doctor").chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    res = run_install(home, script=repo / "install.sh", cwd=repo)
    assert res.returncode != 0
    assert "warning:" in res.stderr.lower()
    assert "DOCTOR_RAN_OK" in res.stdout


def test_installer_skips_schedule_with_reason_and_keeps_plist_without_python3(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        return
    repo = _make_throwaway_repo(tmp_path, include_schedule=True)
    home = tmp_path / "home"
    home.mkdir()

    no_launchctl = _make_restricted_bin(tmp_path, "no_launchctl", exclude={"launchctl"})
    res_no_launchctl = run_install(
        home,
        script=repo / "install.sh",
        cwd=repo,
        path_override=str(no_launchctl),
    )
    assert res_no_launchctl.returncode == 0, res_no_launchctl.stderr
    assert "skip schedule:" in res_no_launchctl.stdout
    assert "launchctl" in res_no_launchctl.stdout

    (repo / "bin" / "install-schedule.sh").chmod(0o644)
    res_nonexec = run_install(home, script=repo / "install.sh", cwd=repo)
    assert res_nonexec.returncode == 0, res_nonexec.stderr
    assert "skip schedule:" in res_nonexec.stdout
    (repo / "bin" / "install-schedule.sh").chmod(0o755)

    stub_dir = tmp_path / "stubbin"
    log_file = tmp_path / "launchctl.log"
    _make_logging_launchctl(stub_dir, log_file)
    res_install = run_install(home, path_prefix=str(stub_dir), script=repo / "install.sh", cwd=repo)
    assert res_install.returncode == 0, res_install.stderr

    no_python = _make_restricted_bin(tmp_path, "no_python", exclude={"python3", "launchctl"})
    (no_python / "launchctl").symlink_to(stub_dir / "launchctl")
    log_file.write_text("")
    res_no_py = run_install(
        home,
        script=repo / "install.sh",
        cwd=repo,
        path_override=str(no_python),
    )
    assert res_no_py.returncode == 0, res_no_py.stderr
    assert "bootstrap " not in log_file.read_text()


def test_ps_skills_sync_surfaces_install_stderr_and_nonzero_warning(tmp_path: Path) -> None:
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], env=git_env, check=True, capture_output=True)

    work = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(work)], env=git_env, check=True, capture_output=True)
    (work / "bin").mkdir(parents=True)
    shutil.copy2(REPO / "bin" / "ps-skills-sync", work / "bin" / "ps-skills-sync")
    (work / "bin" / "ps-skills-sync").chmod(0o755)
    stub_install = work / "install.sh"
    stub_install.write_text(
        "#!/usr/bin/env bash\n"
        "echo 'replace (worktree symlink): /tmp/demo-wt'\n"
        "echo 'skip schedule: launchctl not found'\n"
        "echo 'preserve (foreign symlink): /tmp/demo-foreign' >&2\n"
        "echo 'warning: schedule install failed' >&2\n"
        "exit 7\n"
    )
    stub_install.chmod(0o755)
    subprocess.run(["git", "add", "."], cwd=work, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=work, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=work, env=git_env, check=True, capture_output=True)

    client = tmp_path / "client"
    subprocess.run(["git", "clone", str(origin), str(client)], env=git_env, check=True, capture_output=True)

    (work / "update.txt").write_text("new commit\n")
    subprocess.run(["git", "add", "update.txt"], cwd=work, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "update"], cwd=work, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=work, env=git_env, check=True, capture_output=True)

    home = tmp_path / "home"
    home.mkdir()
    sync_env = {**os.environ, "HOME": str(home)}
    sync_env.pop("VAULT_ROOT", None)
    res = subprocess.run(
        [str(client / "bin" / "ps-skills-sync")],
        cwd=client,
        env=sync_env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = res.stdout + res.stderr
    assert "replace (worktree symlink): /tmp/demo-wt" in res.stdout, combined
    assert "skip schedule: launchctl not found" in res.stdout, combined
    assert "preserve (foreign symlink): /tmp/demo-foreign" in res.stdout, combined
    assert "warning: schedule install failed" in res.stdout, combined
    assert "install.sh" in res.stdout and "7" in res.stdout, combined


if __name__ == "__main__":
    unittest.main()
