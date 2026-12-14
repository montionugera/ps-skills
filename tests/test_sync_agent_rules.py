#!/usr/bin/env python3
"""
Unit tests for bin/sync-agent-rules (generate ~/.gemini/GEMINI.md from ~/.claude/CLAUDE.md).

Every test runs against temp files; the real ~/.claude and ~/.gemini are never touched.
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "bin" / "sync-agent-rules"

SOURCE_TEXT = """# Global Rules

## 1. NO MAGIC

- Tier 3: target tables have non-zero rows.

```bash
@not-an-import.md
```

Use `@Cache` from server-decorator.

@RTK.md
"""
RTK_TEXT = "# RTK\n\nrtk gain\n"


class SyncAgentRulesCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.src_dir = self.tmp / "claude"
        self.dst_dir = self.tmp / "gemini"
        self.src_dir.mkdir()
        self.dst_dir.mkdir()
        self.source = self.src_dir / "CLAUDE.md"
        self.target = self.dst_dir / "GEMINI.md"
        self.local = self.dst_dir / "GEMINI.local.md"
        self.source.write_text(SOURCE_TEXT)
        (self.src_dir / "RTK.md").write_text(RTK_TEXT)

    def tearDown(self):
        self._tmp.cleanup()

    def run_tool(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args,
             "--source", str(self.source), "--target", str(self.target)],
            capture_output=True, text=True, timeout=30,
            env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"},
        )

    def backups(self):
        return sorted(self.dst_dir.glob("GEMINI.md.bak-*"))


class TestWrite(SyncAgentRulesCase):
    def test_write_creates_target_with_generated_header(self):
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.target.read_text()
        first = text.splitlines()[0]
        self.assertIn("GENERATED from", first)
        self.assertIn("CLAUDE.md", first)
        self.assertIn("by sync-agent-rules", first)
        self.assertIn("do not edit by hand", first)

    def test_write_carries_the_source_rules(self):
        self.run_tool("--write")
        self.assertIn("Tier 3: target tables have non-zero rows.", self.target.read_text())

    def test_write_includes_agy_tool_mapping_banner(self):
        self.run_tool("--write")
        text = self.target.read_text()
        self.assertIn("AGY Harness Tool-Mapping Banner", text)
        self.assertIn("invoke_subagent + define_subagent", text)
        self.assertIn("gemini-4-neon", text)

    def test_import_line_is_resolved_inline(self):
        self.run_tool("--write")
        text = self.target.read_text()
        self.assertIn("rtk gain", text)
        self.assertNotIn("\n@RTK.md\n", text)

    def test_at_lines_inside_code_fences_and_mid_line_are_left_alone(self):
        self.run_tool("--write")
        text = self.target.read_text()
        self.assertIn("\n@not-an-import.md\n", text)
        self.assertIn("Use `@Cache` from server-decorator.", text)

    def test_missing_import_is_kept_verbatim_and_warned(self):
        (self.src_dir / "RTK.md").unlink()
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("\n@RTK.md\n", self.target.read_text())
        self.assertIn("RTK.md", proc.stderr)

    def test_import_cycle_terminates(self):
        (self.src_dir / "RTK.md").write_text("# RTK\n\n@CLAUDE.md\n")
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.target.read_text().count("# Global Rules"), 1)

    def test_nested_import_resolves_relative_to_the_importing_file(self):
        (self.src_dir / "sub").mkdir()
        (self.src_dir / "RTK.md").write_text("# RTK\n\n@sub/deep.md\n")
        (self.src_dir / "sub" / "deep.md").write_text("deep rule\n")
        self.run_tool("--write")
        self.assertIn("deep rule", self.target.read_text())

    def test_write_backs_up_the_existing_target_first(self):
        self.target.write_text("hand copy\n")
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "hand copy\n")
        self.assertRegex(backups[0].name, r"^GEMINI\.md\.bak-\d{8}-\d{6}$")
        self.assertIn("Tier 3", self.target.read_text())

    def test_write_is_a_no_op_when_already_in_sync(self):
        self.run_tool("--write")
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.backups(), [])

    def test_local_file_is_appended(self):
        self.local.write_text("# ClickUp Zen RFC\n\nagy-only rule\n")
        self.run_tool("--write")
        text = self.target.read_text()
        self.assertIn("agy-only rule", text)
        self.assertGreater(text.index("agy-only rule"), text.index("rtk gain"))

    def test_refuses_to_write_through_a_symlink_onto_the_source(self):
        self.target.symlink_to(self.source)
        proc = self.run_tool("--write")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.source.read_text(), SOURCE_TEXT)

    def test_missing_source_is_an_error_and_writes_nothing(self):
        self.source.unlink()
        proc = self.run_tool("--write")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.target.exists())


class TestWriteSafety(SyncAgentRulesCase):
    """Review fixes: a backup is never clobbered and the file mode is never tightened."""

    def _load(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import module_from_spec, spec_from_loader
        loader = SourceFileLoader("sync_agent_rules", str(SCRIPT))
        mod = module_from_spec(spec_from_loader("sync_agent_rules", loader))
        loader.exec_module(mod)
        return mod

    def test_two_writes_in_the_same_second_keep_both_backups(self):
        import datetime as real_datetime
        mod = self._load()

        class FrozenClock(real_datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 21, 12, 0, 0)

        mod.datetime = FrozenClock
        self.target.write_text("state one\n")
        mod.write("state two\n", self.source, self.target)
        mod.write("state three\n", self.source, self.target)
        contents = sorted(b.read_text() for b in self.backups())
        self.assertEqual(contents, ["state one\n", "state two\n"])

    def test_write_preserves_the_target_file_mode(self):
        for mode in (0o644, 0o600):
            with self.subTest(mode=oct(mode)):
                self.target.write_text("hand copy\n")
                self.target.chmod(mode)
                self.assertEqual(self.run_tool("--write").returncode, 0)
                self.assertEqual(self.target.stat().st_mode & 0o777, mode)

    def test_a_new_target_is_world_readable_like_any_rules_file(self):
        self.assertEqual(self.run_tool("--write").returncode, 0)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o644)


class TestCheck(SyncAgentRulesCase):
    def test_check_passes_after_write(self):
        self.run_tool("--write")
        proc = self.run_tool("--check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_check_fails_with_a_diff_when_target_is_stale(self):
        self.run_tool("--write")
        self.source.write_text(SOURCE_TEXT.replace("Tier 3", "Tier 3 and Tier 4"))
        proc = self.run_tool("--check")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("+- Tier 3 and Tier 4", proc.stdout)
        self.assertIn("---", proc.stdout)

    def test_check_fails_when_target_is_missing(self):
        proc = self.run_tool("--check")
        self.assertEqual(proc.returncode, 1)

    def test_check_never_writes(self):
        self.target.write_text("hand copy\n")
        self.run_tool("--check")
        self.assertEqual(self.target.read_text(), "hand copy\n")
        self.assertEqual(self.backups(), [])

    def test_check_diff_is_bounded(self):
        self.target.write_text("".join(f"stale line {i}\n" for i in range(500)))
        proc = self.run_tool("--check", "--max-diff-lines", "20")
        self.assertEqual(proc.returncode, 1)
        self.assertLess(len(proc.stdout.splitlines()), 30)
        self.assertIn("more diff line", proc.stdout)

    def test_check_detects_a_change_in_the_local_file(self):
        self.run_tool("--write")
        self.local.write_text("new agy-only rule\n")
        self.assertEqual(self.run_tool("--check").returncode, 1)


class TestCli(SyncAgentRulesCase):
    def test_a_mode_is_required(self):
        self.assertEqual(self.run_tool().returncode, 2)

    def test_check_and_write_are_mutually_exclusive(self):
        self.assertEqual(self.run_tool("--check", "--write").returncode, 2)


CODEX_SOURCE_TEXT = """# Global Rules

## 8. MODEL ROUTING — fit-to-task

- **No Frontier Bricklaying:** Bulk work -> delegate to a fitting worker, and **end the turn immediately**.
- **Content BUILD/REVIEW (`dispatch-worker`, background):** read `media-and-dispatch.md` first.
<!-- TARGET:claude,agy -->
- **Async yield rule:** Always yield the turn after launching a background worker.
<!-- /TARGET -->
<!-- TARGET:codex -->
- **Codex sync rule:** Wait for spawned agents in the same turn.
<!-- /TARGET -->

@RTK.md
"""

CODEX_LOCAL_TEXT = """<!-- Codex-only rules. -->

# RTK - Rust Token Killer (Codex CLI)

Always prefix shell commands with `rtk`.

# Codex turn-ending (user, 2026-11-29: "Why codex auto stop very often")

Codex does NOT wake you when a spawned sub-agent or background command finishes. Ending your turn while work runs = the session stalls until the user types again. So, in Codex only, these override any "end the turn immediately" / "yield the turn" / "never block on a wait" rule above:

- After `spawn_agent`, keep working on independent steps, then call `wait` on the agent(s) in the SAME turn before replying.
- A reply with no tool call ends the turn.

# Repository context and handoffs

- Keep more specific AGENTS instructions in force.
"""


class TestTargetIsolation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.src_dir = self.tmp / ".claude"
        self.agy_dir = self.tmp / ".gemini"
        self.codex_dir = self.tmp / ".codex"
        self.src_dir.mkdir()
        self.agy_dir.mkdir()
        self.codex_dir.mkdir()
        self.source = self.src_dir / "CLAUDE.md"
        self.agy_target = self.agy_dir / "GEMINI.md"
        self.codex_target = self.codex_dir / "AGENTS.md"
        self.codex_local = self.codex_dir / "AGENTS.local.md"
        self.source.write_text(CODEX_SOURCE_TEXT)
        (self.src_dir / "RTK.md").write_text(RTK_TEXT)
        self.codex_local.write_text(CODEX_LOCAL_TEXT)

    def tearDown(self):
        self._tmp.cleanup()

    def run_for(self, target: Path, *args: str):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args,
             "--source", str(self.source), "--target", str(target)],
            capture_output=True, text=True, timeout=30,
            env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"},
        )

    def test_codex_target_excludes_agy_banner_and_async_turn_leaks(self):
        proc = self.run_for(self.codex_target, "--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.codex_target.read_text()
        self.assertNotIn("AGY Harness Tool-Mapping Banner", text)
        self.assertNotIn("invoke_subagent + define_subagent", text)
        self.assertNotIn("end the turn immediately", text.lower())
        self.assertNotIn("dispatch-worker, background", text.lower())
        self.assertNotIn("`dispatch-worker`, background", text.lower())
        self.assertNotIn("yield the turn", text.lower())
        self.assertNotIn("Async yield rule", text)
        self.assertIn("Codex sync rule", text)
        self.assertIn("AGENTS.local.md", text.splitlines()[0])

    def test_codex_turn_ending_is_hoisted_within_first_60_lines_and_not_duplicated(self):
        proc = self.run_for(self.codex_target, "--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = self.codex_target.read_text().splitlines()
        heading_lines = [i for i, ln in enumerate(lines, start=1) if ln.startswith("# Codex turn-ending")]
        self.assertEqual(len(heading_lines), 1, f"expected single hoisted heading, got {heading_lines}")
        self.assertLessEqual(heading_lines[0], 60)
        self.assertIn("# Repository context and handoffs", "\n".join(lines))
        self.assertIn("Always prefix shell commands with `rtk`.", "\n".join(lines))

    def test_agy_target_keeps_banner_and_agy_blocks_but_excludes_codex_blocks(self):
        proc = self.run_for(self.agy_target, "--write")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.agy_target.read_text()
        self.assertIn("AGY Harness Tool-Mapping Banner", text)
        self.assertIn("end the turn immediately", text)
        self.assertIn("Async yield rule", text)
        self.assertNotIn("Codex sync rule", text)

    def test_check_exits_zero_for_both_agy_and_codex_targets(self):
        self.assertEqual(self.run_for(self.agy_target, "--write").returncode, 0)
        self.assertEqual(self.run_for(self.codex_target, "--write").returncode, 0)
        self.assertEqual(self.run_for(self.agy_target, "--check").returncode, 0)
        self.assertEqual(self.run_for(self.codex_target, "--check").returncode, 0)

    def test_explicit_profile_override_on_custom_target_path(self):
        custom = self.tmp / "custom-rules.md"
        proc = self.run_for(custom, "--write", "--profile", "codex", "--local", str(self.codex_local))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = custom.read_text()
        self.assertNotIn("AGY Harness Tool-Mapping Banner", text)
        self.assertNotIn("end the turn immediately", text.lower())
        self.assertEqual(self.run_for(custom, "--check", "--profile", "codex", "--local", str(self.codex_local)).returncode, 0)

    def test_codex_size_guard_rejects_output_over_project_doc_max_bytes(self):
        self.source.write_text("# Global Rules\n\n" + ("x" * 70000) + "\n")
        proc = self.run_for(self.codex_target, "--write")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("65536", proc.stderr)
        self.assertFalse(self.codex_target.exists())

    def test_claude_profile_excludes_agy_banner_and_codex_only_blocks(self):
        claude_out = self.tmp / "out" / "CLAUDE.md"
        proc = self.run_for(claude_out, "--write", "--profile", "claude")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = claude_out.read_text()
        self.assertNotIn("AGY Harness Tool-Mapping Banner", text)
        self.assertIn("Async yield rule", text)
        self.assertNotIn("Codex sync rule", text)

    def test_unclosed_target_block_fails_closed(self):
        self.source.write_text("# Global Rules\n\n<!-- TARGET:claude,agy -->\nnever closed\n")
        proc = self.run_for(self.codex_target, "--write")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unclosed", proc.stderr.lower())
        self.assertFalse(self.codex_target.exists())

    def test_negative_max_bytes_rejected(self):
        proc = self.run_for(self.codex_target, "--write", "--max-bytes", "-1")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.codex_target.exists())


if __name__ == "__main__":
    unittest.main()
