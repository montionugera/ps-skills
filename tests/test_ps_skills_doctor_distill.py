#!/usr/bin/env python3
"""bin/ps-skills-doctor save-side vault checks (I-040): Jev key, cron line, last vault-distill run."""
import importlib.machinery
import importlib.util
import json as _json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DOCTOR_SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "ps-skills-doctor"


def _load_doctor():
    loader = importlib.machinery.SourceFileLoader("ps_skills_doctor", str(DOCTOR_SCRIPT))
    spec = importlib.util.spec_from_loader("ps_skills_doctor", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestVaultDistillCheck(unittest.TestCase):
    """Save-side readiness (I-040): Jev key, cron line, last run age and exit code."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.home = Path(self.temp_dir.name)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("VAULT_ROOT", None)
        os.environ.pop("TYPESAFE_API_KEY", None)
        self.doctor = _load_doctor()
        (self.home / "workspace" / "agentic-vault" / "_meta").mkdir(parents=True)
        self.last = self.home / ".claude" / "state" / "vault-distill" / "last-run.json"
        self.last.parent.mkdir(parents=True)
        self.cron = "40 23 * * * PATH=/usr/bin:/bin ~/.local/bin/vault-distill\n"

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_check(self, crontab, launchd=""):
        issues, warnings = [], []
        self.doctor.check_vault_distill(self.home, issues, warnings, crontab=crontab, launchd=launchd)
        return issues, warnings

    def record(self, hours_ago, code=0):
        self.last.write_text(_json.dumps({"ts": time.time() - hours_ago * 3600, "exit": code, "report": "r.md"}))

    def test_healthy(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        self.record(2)
        self.assertEqual(self.run_check(self.cron), ([], []))

    def test_key_in_zshrc_counts(self):
        (self.home / ".zshrc").write_text('export TYPESAFE_API_KEY="abc"\n')
        self.record(2)
        self.assertEqual(self.run_check(self.cron), ([], []))

    def test_missing_key_is_a_warning(self):
        (self.home / ".zshrc").write_text("export TYPESAFE_API_KEY=$FROM_ELSEWHERE\n")
        self.record(2)
        issues, warnings = self.run_check(self.cron)
        self.assertEqual(issues, [])
        self.assertTrue(any("no Jev key" in w for w in warnings), warnings)

    def test_no_cron_line_is_a_warning(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        issues, warnings = self.run_check("55 23 * * * other-job\n")
        self.assertEqual(issues, [])
        self.assertTrue(any("no cron line" in w for w in warnings), warnings)

    def test_launchd_job_replaces_the_cron_line(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        self.record(2)
        launchd = "-\t0\tlocal.vault-distill\n"
        self.assertEqual(self.run_check("", launchd=launchd), ([], []))

    def test_cron_without_a_run_is_a_warning(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        issues, warnings = self.run_check(self.cron)
        self.assertEqual(issues, [])
        self.assertTrue(any("no run is recorded" in w for w in warnings), warnings)

    def test_stale_run_is_an_issue(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        self.record(40)
        issues, _ = self.run_check(self.cron)
        self.assertTrue(any("40 hours ago" in i for i in issues), issues)

    def test_degraded_run_is_a_warning(self):
        os.environ["TYPESAFE_API_KEY"] = "k"
        self.record(2, code=2)
        issues, warnings = self.run_check(self.cron)
        self.assertEqual(issues, [])
        self.assertTrue(any("exited 2" in w for w in warnings), warnings)

    def test_no_vault_is_skipped(self):
        shutil.rmtree(self.home / "workspace")
        self.assertEqual(self.run_check(""), ([], []))


def _valid_plist(program: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        "  <key>Label</key><string>local.vault-distill</string>\n"
        f"  <key>ProgramArguments</key><array><string>{program}</string></array>\n"
        "</dict></plist>\n"
    )


def _run_doctor_cli(home: Path, stub_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{stub_dir}:/usr/bin:/bin",
    }
    env.pop("VAULT_ROOT", None)
    return subprocess.run(
        [sys.executable, str(DOCTOR_SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _write_launchctl_stub(stub_dir: Path, print_output: str = "", print_exit: int = 0) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / "launchctl"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "print" ]; then\n'
        f"  cat <<'EOF'\n{print_output}\nEOF\n"
        f"  exit {print_exit}\n"
        "fi\n"
        "exit 0\n"
    )
    stub.chmod(0o755)


class TestManagedLiveLinksCheck(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.doctor = _load_doctor()

    def test_healthy_live_links_report_nothing(self):
        repo = self.root / "ps-skills"
        (repo / "bin").mkdir(parents=True)
        (repo / "skills" / "agentic-vault" / "hooks").mkdir(parents=True)
        (repo / "engine" / "ps-release-workflow").mkdir(parents=True)
        (repo / "bin" / "vault-distill").write_text("#!/bin/sh\n")
        (repo / "skills" / "agentic-vault" / "hooks" / "vault-recall.py").write_text("")

        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".gemini" / "config" / "hooks").mkdir(parents=True)
        (self.home / ".claude" / "skills").mkdir(parents=True)
        (self.home / ".local" / "bin" / "vault-distill").symlink_to(repo / "bin" / "vault-distill")
        (self.home / ".claude" / "hooks" / "vault-recall.py").symlink_to(
            repo / "skills" / "agentic-vault" / "hooks" / "vault-recall.py"
        )
        (self.home / ".gemini" / "config" / "hooks" / "vault-recall.py").symlink_to(
            repo / "skills" / "agentic-vault" / "hooks" / "vault-recall.py"
        )
        (self.home / ".claude" / "skills" / "agentic-vault").symlink_to(repo / "skills" / "agentic-vault")
        (self.home / ".claude" / "ps-release-workflow").symlink_to(repo / "engine" / "ps-release-workflow")

        issues = []
        self.doctor.check_managed_links(self.home, issues)
        self.assertEqual(issues, [])

    def test_live_link_into_worktree_is_an_issue(self):
        wt = self.root / "ps-skills" / ".claude" / "worktrees" / "_release"
        (wt / "bin").mkdir(parents=True)
        (wt / "skills" / "agentic-vault" / "hooks").mkdir(parents=True)
        (wt / "bin" / "vault-distill").write_text("#!/bin/sh\n")
        (wt / "skills" / "agentic-vault" / "hooks" / "vault-recall.py").write_text("")

        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".gemini" / "config" / "hooks").mkdir(parents=True)
        (self.home / ".local" / "bin" / "vault-distill").symlink_to(wt / "bin" / "vault-distill")
        (self.home / ".claude" / "hooks" / "vault-recall.py").symlink_to(
            wt / "skills" / "agentic-vault" / "hooks" / "vault-recall.py"
        )
        (self.home / ".gemini" / "config" / "hooks" / "vault-recall.py").symlink_to(
            wt / "skills" / "agentic-vault" / "hooks" / "vault-recall.py"
        )

        issues = []
        self.doctor.check_managed_links(self.home, issues)
        self.assertEqual(len(issues), 3, issues)
        for name in ("vault-distill", ".claude/hooks/vault-recall.py", ".gemini/config/hooks/vault-recall.py"):
            self.assertTrue(any(name in i and ".claude/worktrees/" in i for i in issues), issues)

    def test_dangling_live_link_is_an_issue(self):
        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".local" / "bin" / "vault-distill").symlink_to(self.root / "gone" / "vault-distill")
        (self.home / ".claude" / "hooks" / "vault-recall.py").symlink_to(self.root / "gone" / "vault-recall.py")

        issues = []
        self.doctor.check_managed_links(self.home, issues)
        self.assertEqual(len(issues), 2, issues)
        self.assertTrue(any("vault-distill" in i and "dangling" in i.lower() for i in issues), issues)
        self.assertTrue(any("vault-recall.py" in i and "dangling" in i.lower() for i in issues), issues)

    def test_cli_strict_flags_worktree_and_dangling_links(self):
        wt = self.root / "ps-skills" / ".claude" / "worktrees" / "_release"
        (wt / "bin").mkdir(parents=True)
        (wt / "bin" / "vault-distill").write_text("#!/bin/sh\n")
        (self.home / ".local" / "bin").mkdir(parents=True)
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        (self.home / ".local" / "bin" / "vault-distill").symlink_to(wt / "bin" / "vault-distill")
        (self.home / ".claude" / "hooks" / "vault-recall.py").symlink_to(self.root / "gone" / "vault-recall.py")

        stub_dir = self.root / "stubbin"
        _write_launchctl_stub(stub_dir)
        res = _run_doctor_cli(self.home, stub_dir, "--strict")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("vault-distill", res.stdout)
        self.assertIn("vault-recall.py", res.stdout)

    def test_managed_bins_matches_install_sh_links(self):
        install_sh = (DOCTOR_SCRIPT.parent.parent / "install.sh").read_text()
        linked_bins = re.findall(r'^link\s+"[^"]+"\s+"\$BIN_HOME/([^"]+)"', install_sh, re.M)
        self.assertTrue(linked_bins)
        self.assertEqual(set(self.doctor.MANAGED_BINS), set(linked_bins))
        self.assertEqual(len(self.doctor.MANAGED_BINS), len(set(self.doctor.MANAGED_BINS)))


class TestVaultDistillPlistCheck(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.home = self.root / "home"
        self.plist = self.home / "Library" / "LaunchAgents" / "local.vault-distill.plist"
        self.plist.parent.mkdir(parents=True)
        program_path = self.home / ".local" / "bin" / "vault-distill"
        program_path.parent.mkdir(parents=True, exist_ok=True)
        program_path.write_text("#!/bin/sh\nexit 0\n")
        program_path.chmod(0o755)
        self.program_path = program_path
        self.program = str(program_path)
        self.doctor = _load_doctor()

    def test_missing_plist_reports_nothing(self):
        issues = []
        self.doctor.check_vault_distill_plist(self.home, issues, launchctl_print="")
        self.assertEqual(issues, [])

    def test_valid_plist_matching_launchctl_reports_nothing(self):
        self.plist.write_text(_valid_plist(self.program))
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print=f"\tstate = waiting\n\tprogram = {self.program}\n",
        )
        self.assertEqual(issues, [])

    def test_json_plist_is_an_issue(self):
        self.plist.write_text('{"Hour":23,"Minute":40}')
        issues = []
        self.doctor.check_vault_distill_plist(self.home, issues, launchctl_print="")
        self.assertTrue(any("json" in i.lower() for i in issues), issues)

    def test_corrupt_plist_is_an_issue(self):
        self.plist.write_text("<<<not valid plist>>>")
        issues = []
        self.doctor.check_vault_distill_plist(self.home, issues, launchctl_print="")
        self.assertTrue(issues)

    def test_plist_missing_label_is_an_issue(self):
        self.plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<plist version="1.0"><dict>\n'
            f"  <key>ProgramArguments</key><array><string>{self.program}</string></array>\n"
            "</dict></plist>\n"
        )
        issues = []
        self.doctor.check_vault_distill_plist(self.home, issues, launchctl_print="")
        self.assertTrue(any("Label" in i for i in issues), issues)

    def test_plist_missing_program_arguments_is_an_issue(self):
        self.plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<plist version="1.0"><dict>\n'
            "  <key>Label</key><string>local.vault-distill</string>\n"
            "</dict></plist>\n"
        )
        issues = []
        self.doctor.check_vault_distill_plist(self.home, issues, launchctl_print="")
        self.assertTrue(any("ProgramArguments" in i for i in issues), issues)

    def test_plist_program_mismatch_with_launchctl_is_an_issue(self):
        self.plist.write_text(_valid_plist(self.program))
        other_program = "/Users/example/ps-skills/.claude/worktrees/_release/bin/vault-distill"
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print=f"\tstate = waiting\n\tprogram = {other_program}\n",
        )
        self.assertTrue(any("differs from launchctl print" in i for i in issues), issues)

    def test_cli_strict_with_stubbed_launchctl_flags_program_mismatch(self):
        self.plist.write_text(_valid_plist(self.program))
        stub_dir = self.root / "stubbin"
        _write_launchctl_stub(stub_dir, print_output="\tprogram = /tmp/wrong/vault-distill")
        res = _run_doctor_cli(self.home, stub_dir, "--strict")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("differs from launchctl print", res.stdout)

    def test_unloaded_job_reports_issue_via_stubbed_launchctl(self):
        self.plist.write_text(_valid_plist(self.program))
        stub_dir = self.root / "stubbin"
        _write_launchctl_stub(stub_dir, print_output="Could not find service", print_exit=113)
        res = _run_doctor_cli(self.home, stub_dir, "--strict")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("plist present but job not loaded", res.stdout)

    def test_plist_program_key_accepted_as_alternative(self):
        self.plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            "  <key>Label</key><string>local.vault-distill</string>\n"
            f"  <key>Program</key><string>{self.program}</string>\n"
            "</dict></plist>\n"
        )
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print=f"\tstate = waiting\n\tprogram = {self.program}\n",
        )
        self.assertEqual(issues, [])

    def test_plist_missing_program_target_is_an_issue(self):
        self.program_path.unlink()
        self.plist.write_text(_valid_plist(self.program))
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print=f"\tstate = waiting\n\tprogram = {self.program}\n",
        )
        self.assertTrue(any("does not exist" in i for i in issues), issues)

    def test_plist_non_executable_program_target_is_an_issue(self):
        self.program_path.chmod(0o644)
        self.plist.write_text(_valid_plist(self.program))
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print=f"\tstate = waiting\n\tprogram = {self.program}\n",
        )
        self.assertTrue(any("not executable" in i for i in issues), issues)

    def test_launchctl_print_missing_program_line_reports_mismatch(self):
        self.plist.write_text(_valid_plist(self.program))
        issues = []
        self.doctor.check_vault_distill_plist(
            self.home,
            issues,
            launchctl_print="\tstate = waiting\n\tHour = 23\n",
        )
        self.assertTrue(any("differs from launchctl print" in i for i in issues), issues)


if __name__ == "__main__":
    unittest.main()
