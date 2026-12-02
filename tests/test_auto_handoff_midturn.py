#!/usr/bin/env python3
"""Tests for skills/handoff/hooks/auto-handoff-midturn.py (PreToolUse mid-turn context check)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "skills" / "handoff" / "hooks" / "auto-handoff-midturn.py"


class MidturnTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.session = f"t-{uuid.uuid4().hex}"
        self.transcript = self.dir / "t.jsonl"
        self.log = self.dir / "log.jsonl"

    def write(self, *tokens, extra=()):
        lines = [json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": t}}}) for t in tokens]
        self.transcript.write_text("\n".join(list(lines) + list(extra)) + "\n")

    def run_hook(self, notices=True, stdin=None, **payload):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_AUTO_HANDOFF") and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log)})
        if notices:
            env["CLAUDE_AUTO_HANDOFF_NOTICES"] = "1"
        data = stdin if stdin is not None else json.dumps(
            {"session_id": self.session, "transcript_path": str(self.transcript), **payload})
        r = subprocess.run([sys.executable, str(HOOK)], input=data, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")
        return json.loads(r.stdout) if r.stdout.strip() else None

    def test_advisor_iteration_is_not_double_counted(self):
        # top-level totals sum three iterations (~256k); the real context is the last message (129140)
        usage = {"input_tokens": 4, "cache_read_input_tokens": 250165, "cache_creation_input_tokens": 3300,
                 "iterations": [
                     {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 123000, "cache_creation_input_tokens": 1000},
                     {"type": "advisor_message", "input_tokens": 127338},
                     {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 126985, "cache_creation_input_tokens": 2153}]}
        self.transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n")
        self.assertIsNone(self.run_hook())
        self.assertFalse(self.log.exists())

    def test_note_never_promises_a_handoff(self):
        self.write(330_000)
        note = self.run_hook()["hookSpecificOutput"]["additionalContext"]
        self.assertIn("The Stop hook decides whether a handoff runs", note)
        self.assertIn("Do not tell the owner a handoff, new tab or tab close is happening", note)

    def test_under_lowest_level_is_silent(self):
        # Old 260k level stays completely silent under bumped 320k lowest level
        self.write(260_000)
        self.assertIsNone(self.run_hook())
        self.assertFalse(self.log.exists())

    def test_notice_once_per_level_then_next_level(self):
        self.write(330_000)
        out = self.run_hook()
        self.assertIn("330000", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_hook())
        self.write(330_000, 410_000)
        self.assertIn("past 400000", self.run_hook()["hookSpecificOutput"]["additionalContext"])

    def test_notices_off_by_default_logs_only(self):
        self.write(330_000)
        self.assertIsNone(self.run_hook(notices=False))
        self.assertTrue(self.log.exists())
        self.assertTrue((self.dir / f"claude-auto-handoff-{self.session}.midturn.dry").exists())
        self.assertFalse((self.dir / f"claude-auto-handoff-{self.session}.midturn").exists())

    def test_subagent_call_ignored(self):
        self.write(330_000)
        self.assertIsNone(self.run_hook(agent_id="a1"))

    def test_sidechain_and_zero_usage_skipped(self):
        side = json.dumps({"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 900_000}}})
        zero = json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 0}}})
        self.write(100_000, extra=(side, zero))
        self.assertIsNone(self.run_hook())

    def test_kill_switch(self):
        self.write(330_000)
        env_out = subprocess.run(
            [sys.executable, str(HOOK)], capture_output=True, text=True, timeout=30,
            input=json.dumps({"session_id": self.session, "transcript_path": str(self.transcript)}),
            env={**{k: v for k, v in os.environ.items() if k != "OPENBOT_AGENT_PROCESS"}, "CLAUDE_AUTO_HANDOFF": "0", "CLAUDE_AUTO_HANDOFF_NOTICES": "1",
                 "CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log)})
        self.assertEqual(env_out.stdout, "")

    def test_bad_input_never_breaks(self):
        for stdin in ("", "garbage", "[]", "null", json.dumps({"transcript_path": "/nonexistent"}),
                      json.dumps({"transcript_path": str(self.dir)})):
            self.assertIsNone(self.run_hook(stdin=stdin))

    def test_huge_line_in_tail(self):
        self.write(330_000, extra=("x" * (6 << 20),))
        self.assertIsNone(self.run_hook())  # newest usage is out of the tail: silent, no crash or hang

    def test_session_id_cannot_escape_state_dir(self):
        self.write(330_000)
        self.run_hook(session_id="../../escaped")
        self.assertFalse((self.dir.parent / "escaped.midturn").exists())
        self.assertTrue(any(p.name.startswith("claude-auto-handoff-") for p in self.dir.iterdir()))

    def test_agy_preinvocation_emits_inject_steps_ephemeral_message(self):
        conv_id = f"agy-mid-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        # 1,600,000 bytes -> 400,000 tokens (passes AGY 300k & 380k levels)
        (logs_dir / "transcript_full.jsonl").write_text("m" * 1_600_000)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({
            "CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir),
            "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
            "AGY_APP_DATA_DIR": str(app_dir),
        })
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertIn("injectSteps", out)
        self.assertIn("past 380000", out["injectSteps"][0]["ephemeralMessage"])

        # Second invocation at same level returns empty object "{}"
        r2 = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(json.loads(r2.stdout), {})

    def test_agy_preinvocation_150k_tokens_is_silent(self):
        conv_id = f"agy-mid-150k-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-150k"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        # 1,000,000 bytes -> 250,000 tokens (below bumped 300,000 lowest level)
        (logs_dir / "transcript_full.jsonl").write_text("m" * 1_000_000)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({
            "CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir),
            "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
            "AGY_APP_DATA_DIR": str(app_dir),
        })
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})


    def test_agy_preinvocation_ignores_preallocated_db_wal_when_transcript_exists(self):
        conv_id = f"agy-mid-prec-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-prec"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        # 20 KB compact transcript (~5,000 tokens, below 100k level)
        (logs_dir / "transcript.jsonl").write_text("m" * 20_000)
        conv_dir = app_dir / "conversations"
        conv_dir.mkdir(parents=True)
        # 491,520 bytes SQLite WAL pre-allocation (would be 122,880 tokens if not ignored)
        (conv_dir / f"{conv_id}.db").write_bytes(b"d" * 491_520)
        (conv_dir / f"{conv_id}.db-wal").write_bytes(b"w" * 491_520)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({
            "CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir),
            "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
            "AGY_APP_DATA_DIR": str(app_dir),
        })
        payload = {"conversationId": conv_id, "transcriptPath": str(conv_dir / f"{conv_id}.db"), "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})


    def test_t3_delegated_subagent_transcript_ignored(self):
        header = json.dumps({
            "type": "queue-operation",
            "content": "Act as the implementation sub-agent for this task.\n\nImplement Wave 1.",
        })
        usage = json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 350_000}}})
        self.transcript.write_text(header + "\n" + usage + "\n")
        self.assertIsNone(self.run_hook())
        self.assertFalse(self.log.exists())

    def test_agy_checkpoint_resets_active_transcript_bytes(self):
        conv_id = f"agy-chk-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-chk"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        # 800 KB before CHECKPOINT (would be 200k tokens), 12 KB after CHECKPOINT (~3k tokens)
        pre_chk = ("m" * 800_000) + "\n"
        chk = '{"step_index":42,"source":"SYSTEM","type":"CHECKPOINT","status":"DONE"}\n'
        post_chk = ("a" * 12_000) + "\n"
        (logs_dir / "transcript.jsonl").write_text(pre_chk + chk + post_chk)

        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({
            "CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir),
            "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
            "AGY_APP_DATA_DIR": str(app_dir),
        })
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})

    # --- Fix A: a multi-iteration record is measured by its last message iteration ---

    def test_multi_iteration_record_is_not_double_counted(self):
        # req_011CgD1q: top level sums to 256,557; the real context is 129,395.
        usage = {
            "input_tokens": 4, "cache_creation_input_tokens": 5147, "cache_read_input_tokens": 251406,
            "iterations": [
                {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 124246,
                 "cache_creation_input_tokens": 2914},
                {"type": "advisor_message", "input_tokens": 129387},
                {"type": "message", "input_tokens": 2, "cache_read_input_tokens": 127160,
                 "cache_creation_input_tokens": 2233},
            ],
        }
        self.transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n")
        self.assertIsNone(self.run_hook())
        self.assertFalse(self.log.exists())

    # --- Fix C: "end your turn" only when the next Stop is certain to hand off ---

    def git_repo(self, dirty):
        repo = self.dir / "repo"
        repo.mkdir()
        git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        git_env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=git_env)
        git("init", "-q")
        (repo / "f.txt").write_text("one\n")
        git("add", "f.txt")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
        if dirty:
            (repo / "f.txt").write_text("two\n")
        return str(repo)

    def note(self, out):
        self.assertIsNotNone(out, "hook stayed silent, want a note")
        return out["hookSpecificOutput"]["additionalContext"]

    def decisions(self):
        return [json.loads(line)["decision"] for line in self.log.read_text().splitlines()]

    def test_safe_point_gets_the_stop_instruction(self):
        self.write(330_000)
        note = self.note(self.run_hook(cwd=self.git_repo(dirty=False)))
        self.assertIn("end your turn", note)
        self.assertEqual(self.decisions(), ["midturn-notice"])

    def test_dirty_tree_gets_a_warning_only(self):
        self.write(330_000)
        note = self.note(self.run_hook(cwd=self.git_repo(dirty=True)))
        self.assertIn("330000", note)
        self.assertNotIn("end your turn", note)
        self.assertIn("continue", note)
        self.assertEqual(self.decisions(), ["midturn-warning"])

    def test_work_delta_blocked_gets_a_warning_only(self):
        # 2 turns: 300k -> 330k (delta = 30k < 100k). Tree is clean, but work delta is blocked.
        self.write(300_000, 330_000)
        note = self.note(self.run_hook(cwd=self.git_repo(dirty=False)))
        self.assertIn("330000", note)
        self.assertNotIn("end your turn", note)
        self.assertIn("continue", note)
        self.assertEqual(self.decisions(), ["midturn-warning"])

    def test_dirty_tree_at_the_stop_hard_cap_gets_the_stop_instruction(self):
        cwd = self.git_repo(dirty=True)
        self.write(330_000)
        self.assertNotIn("end your turn", self.note(self.run_hook(cwd=cwd)))
        self.write(330_000, 480_000)  # hard cap = 1.5 x the 320,000 Stop threshold
        self.assertIn("end your turn", self.note(self.run_hook(cwd=cwd)))

    def test_pending_background_work_gets_a_warning_only(self):
        launch = json.dumps({"type": "user", "message": {"content": "Command running in " +
                                                          "background with ID: bj91cspfy. Output"}})
        self.write(330_000, extra=(launch,))
        self.assertNotIn("end your turn", self.note(self.run_hook()))

    def test_already_handed_off_gets_a_warning_only(self):
        (self.dir / f"claude-auto-handoff-{self.session}.flag").write_text("325000")
        self.write(330_000)
        self.assertNotIn("end your turn", self.note(self.run_hook()))

    def test_after_a_stop_drain_block_gets_a_warning_only(self):
        # The Stop hook blocked once with its drain notice, so later stops in that continuation
        # carry stop_hook_active=true and the Stop hook stays silent: no stop instruction.
        (self.dir / f"claude-auto-handoff-{self.session}.drain").write_text("325000")
        self.write(330_000)
        self.assertNotIn("end your turn", self.note(self.run_hook(cwd=self.git_repo(dirty=False))))

    def test_stop_threshold_above_context_gets_a_warning_only(self):
        self.write(330_000)
        out = self.run_hook_env({"CLAUDE_AUTO_HANDOFF_THRESHOLD": "350000"})
        self.assertNotIn("end your turn", self.note(out))

    def run_hook_env(self, extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_AUTO_HANDOFF") and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "CLAUDE_AUTO_HANDOFF_NOTICES": "1", **extra_env})
        r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, env=env, timeout=30,
                           input=json.dumps({"session_id": self.session, "transcript_path": str(self.transcript)}))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def test_agy_below_hard_cap_gets_a_warning_only(self):
        # 400,000 tokens (1,600,000 bytes): past the AGY 380,000 Stop threshold but under its 520,000 hard cap;
        # fullyIdle is unknown mid-turn, so only the hard cap makes the Stop certain.
        out = self.run_agy(1_600_000)
        msg = out["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("past 380000", msg)
        self.assertNotIn("end your turn", msg)

    def test_agy_at_hard_cap_gets_the_stop_instruction(self):
        # Progressive growth on the SAME conv_id: 470k (past 460k warning) -> 530k (past 520k hard cap stop instruction)
        conv_id = f"agy-prog-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-prog"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "AGY_APP_DATA_DIR": str(app_dir)})
        payload = json.dumps({"conversationId": conv_id, "workspacePaths": [str(self.dir)]})

        (logs_dir / "transcript_full.jsonl").write_text("m" * 1_880_000)  # 470,000 tokens
        r1 = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, env=env, timeout=30)
        msg1 = json.loads(r1.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("past 460000", msg1)
        self.assertNotIn("end your turn", msg1)

        (logs_dir / "transcript_full.jsonl").write_text("m" * 2_120_000)  # 530,000 tokens >= 520,000 hard cap
        r2 = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True, env=env, timeout=30)
        msg2 = json.loads(r2.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("past 520000", msg2)
        self.assertIn("end your turn", msg2)

    def test_agy_turn0_preallocated_db_wal_without_transcript_is_silent(self):
        conv_id = f"agy-turn0-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-turn0"
        conv_dir = app_dir / "conversations"
        conv_dir.mkdir(parents=True)
        # 557,056 bytes SQLite WAL pre-allocation before transcript.jsonl exists (was 139,264 fake tokens)
        (conv_dir / f"{conv_id}.db").write_bytes(b"d" * 32_768)
        (conv_dir / f"{conv_id}.db-wal").write_bytes(b"w" * 524_288)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "AGY_APP_DATA_DIR": str(app_dir)})
        payload = {"conversationId": conv_id, "transcriptPath": str(conv_dir / f"{conv_id}.db"), "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})
        self.assertFalse(self.log.exists())

    def test_agy_planner_response_exact_tokens_beat_byte_estimate(self):
        conv_id = f"agy-exact-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-exact"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        user_step = json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi" + ("x" * 600_000)})
        planner_step = json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                                   "input_tokens": 15_000, "cache_read_tokens": 25_000, "output_tokens": 400})
        (logs_dir / "transcript.jsonl").write_text(user_step + "\n" + planner_step + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "AGY_APP_DATA_DIR": str(app_dir)})
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})

    def test_agy_invoke_subagent_transcript_ignored(self):
        conv_id = f"agy-sub-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-sub"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        sys_step = json.dumps({
            "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
            "content": "The following is a <SYSTEM_MESSAGE>\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-13T00:00:00Z sender=a45d85c1-13bc-4768-9bf9-1f68a4b94ae4 priority=MESSAGE_PRIORITY_HIGH content=Audit this",
        })
        planner_step = json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                                   "input_tokens": 100_000, "cache_read_tokens": 80_000, "output_tokens": 500})
        (logs_dir / "transcript.jsonl").write_text(sys_step + "\n" + planner_step + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "AGY_APP_DATA_DIR": str(app_dir)})
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})

    def test_false_checkpoint_in_tool_result_does_not_reset_latest_context(self):
        # Line 1: assistant usage at 330_000
        l1 = json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 330_000}}})
        # Line 2: tool result containing CHECKPOINT and # Resuming from a compaction in diff text
        l2 = json.dumps({
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "CHECKPOINT in diff\n# Resuming from a compaction"}]},
        })
        self.transcript.write_text(l1 + "\n" + l2 + "\n")
        out = self.run_hook()
        self.assertIsNotNone(out)
        self.assertIn("330000", out["hookSpecificOutput"]["additionalContext"])

    def test_openbot_agent_process_is_a_noop_past_every_level(self):
        self.write(600_000)
        self.assertIsNone(self.run_hook_env({"OPENBOT_AGENT_PROCESS": "1"}))
        self.assertFalse(self.log.exists())

    def test_openbot_agent_process_unset_or_zero_still_notes(self):
        self.write(600_000)
        self.assertIn("600000", self.note(self.run_hook_env({"OPENBOT_AGENT_PROCESS": "0"})))
        self.session = f"t-{uuid.uuid4().hex}"
        self.assertIn("600000", self.note(self.run_hook_env({"OPENBOT_AGENT_PROCESS": ""})))

    def test_openbot_agent_process_agy_emits_empty_object(self):
        self.assertEqual(self.run_agy(2_400_000, {"OPENBOT_AGENT_PROCESS": "1"}), {})
        self.assertFalse(self.log.exists())

    def run_agy(self, nbytes, extra_env=None):
        conv_id = f"agy-c-{uuid.uuid4().hex}"
        app_dir = self.dir / "agy-app-c"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "transcript_full.jsonl").write_text("m" * nbytes)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_AUTO_HANDOFF", "AGY_AUTO_HANDOFF")) and k != "OPENBOT_AGENT_PROCESS"}
        env.update({"CLAUDE_AUTO_HANDOFF_STATE_DIR": str(self.dir), "CLAUDE_AUTO_HANDOFF_LOG": str(self.log),
                    "AGY_APP_DATA_DIR": str(app_dir), **(extra_env or {})})
        payload = {"conversationId": conv_id, "workspacePaths": [str(self.dir)]}
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)


if __name__ == "__main__":
    unittest.main()

