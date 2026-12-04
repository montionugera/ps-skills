#!/usr/bin/env python3
"""Tests for the closing banner of skills/handoff/scripts/herdr-handoff.sh.

A fake `herdr` on PATH answers the few calls the script makes; its pane status comes from
FAKE_STATUS. Nothing here starts an agent or a real Herdr tab."""
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "handoff" / "scripts" / "herdr-handoff.sh"

# Every test env drops HERDR_* variables, so a test that does not set HERDR_HANDOFF_LEDGER
# would write to the real ~/.local/state/handoff/ledger.jsonl. XDG_STATE_HOME survives that
# filter, so pointing it at a temp folder keeps every run out of the user's real ledger.
_STATE = tempfile.TemporaryDirectory()
_SAVED_XDG = os.environ.get("XDG_STATE_HOME")


def setUpModule():
    os.environ["XDG_STATE_HOME"] = _STATE.name


def tearDownModule():
    if _SAVED_XDG is None:
        os.environ.pop("XDG_STATE_HOME", None)
    else:
        os.environ["XDG_STATE_HOME"] = _SAVED_XDG
    _STATE.cleanup()

FAKE_HERDR = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "status server") echo "${FAKE_SERVER_STATUS:-status: running}" ;;
  "pane current")
    if [ -n "${FAKE_CALLER_WS:-}" ] || [ -n "${FAKE_CALLER_CWD:-}" ] || [ -n "${FAKE_CALLER_AGENT:-}" ] || [ -n "${FAKE_CALLER_SESSION:-}" ]; then
      echo '{"result":{"pane":{"pane_id":"p1","tab_id":"'"${FAKE_CALLER_TAB:-}"'","workspace_id":"'"${FAKE_CALLER_WS:-}"'","cwd":"'"${FAKE_CALLER_CWD:-}"'","agent":"'"${FAKE_CALLER_AGENT:-}"'","agent_session":{"agent":"'"${FAKE_CALLER_AGENT:-}"'","kind":"id","value":"'"${FAKE_CALLER_SESSION:-}"'"}}}}'
    fi
    ;;
  "tab get") echo '{"result":{"tab":{"tab_id":"'"$3"'","label":"'"${FAKE_SOURCE_LABEL:-zsh}"'","focused":'"${FAKE_SOURCE_FOCUSED:-true}"'}}}' ;;
  "tab create")
    [ -n "${FAKE_CREATE_FAIL:-}" ] && { echo '{"error":{"code":"boom","message":"no"}}'; exit 1; }
    ws=focused-ws; prev=""
    for a in "$@"; do [ "$prev" = "--workspace" ] && ws=$a; prev=$a; done
    if [ -n "${FAKE_WS_NOT_FOUND:-}" ] && [ "$ws" != focused-ws ]; then
      echo '{"error":{"code":"workspace_not_found","message":"workspace not found"}}'; exit 1
    fi
    echo '{"result":{"tab":{"tab_id":"t9","workspace_id":"'"${FAKE_ACTUAL_WS:-$ws}"'"},"root_pane":{"pane_id":"p9"}}}'
    ;;
  "tab list") if [ -n "${FAKE_TAB_LIST:-}" ]; then echo "$FAKE_TAB_LIST"; else echo '{"result":{"tabs":[]}}'; fi ;;
  "pane list") echo '{"result":{"panes":[{"pane_id":"p9"}]}}' ;;
  "pane run")
    [ -n "${FAKE_RUN_FAIL:-}" ] && { [ -n "${FAKE_RUN_ERR:-}" ] && echo "$FAKE_RUN_ERR" >&2; exit 1; }
    [ -z "${FAKE_NO_CLAIM:-}" ] && [ -n "${FAKE_CLAIM_DIR:-}" ] && mkdir -p "$FAKE_CLAIM_DIR"
    ;;
  "pane get") echo '{"result":{"pane":{"agent":"claude","agent_status":"'"$FAKE_STATUS"'"}}}' ;;
  "pane read")
    [ -n "${FAKE_PANE_READ:-}" ] && printf '%s\n' "$FAKE_PANE_READ"
    ;;
esac
exit 0
"""


class HerdrHandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        (d / "bin").mkdir()
        herdr = d / "bin" / "herdr"
        herdr.write_text(FAKE_HERDR)
        herdr.chmod(herdr.stat().st_mode | stat.S_IXUSR)
        t3 = d / "bin" / "t3"  # the T3 fallback must never reach the real CLI
        t3.write_text("#!/usr/bin/env bash\nexit 0\n")
        t3.chmod(t3.stat().st_mode | stat.S_IXUSR)
        self.log = d / "herdr.log"
        self.doc = d / "handoff-2026-10-19-test.md"
        self.doc.write_text("# Handoff\n## 1. Main Context\n## 4. Next\n")
        self.ledger = d / "state" / "ledger.jsonl"

    def run_script(self, *args, status="working", timeout=2, extra_env=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE", "ANTIGRAVITY", "AGY", "CODEX", "OPENCODE", "CURSOR", "GEMINI"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
            "FAKE_STATUS": status, "HERDR_TAB_ID": "t1", "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": str(timeout), "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_HANDOFF_LEDGER": str(self.ledger),
        })
        env.update(extra_env or {})
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan", "--multiplexer", "herdr",
             "--cwd", self.tmp.name, *args],
            capture_output=True, text=True, env=env, timeout=60,
        )
        return r

    def reset_claim(self):
        shutil.rmtree(f"{self.doc}.claim", ignore_errors=True)

    def tab_create_line(self):
        return next(l for l in self.log.read_text().splitlines() if l.startswith("tab create"))

    def test_new_tab_is_pinned_to_the_callers_workspace(self):
        r = self.run_script("--running", "1", extra_env={"HERDR_WORKSPACE_ID": "w7"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--workspace w7", self.tab_create_line())

    def test_new_tab_omits_workspace_when_not_inside_herdr(self):
        r = self.run_script("--running", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("--workspace", self.tab_create_line())

    def test_running_agents_keep_the_tab_open_and_never_say_safe(self):
        r = self.run_script("--running", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("KEEP THIS TAB OPEN", r.stdout)
        self.assertIn("2 agents still running", r.stdout)
        self.assertNotIn("SAFE", r.stdout)
        self.assertNotIn("Closing THIS tab", r.stdout)

    def test_running_agents_win_over_close_source(self):
        r = self.run_script("--running", "1", "--close-source")
        self.assertIn("KEEP THIS TAB OPEN", r.stdout)
        self.assertNotIn("Closing THIS tab", r.stdout)

    def test_running_zero_closes_the_source_tab(self):
        r = self.run_script("--running", "0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Closing THIS tab (t1)", r.stdout)
        self.assertNotIn("KEEP", r.stdout)

    def test_leading_zero_is_decimal_not_octal(self):
        r = self.run_script("--running", "08")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("KEEP THIS TAB OPEN — 8 agents still running", r.stdout)
        self.assertNotIn("Closing THIS tab", r.stdout)

    def test_non_numeric_confirm_timeout_falls_back(self):
        r = self.run_script("--running", "1", timeout="abc")
        self.assertIn("HANDOFF CONFIRMED", r.stdout)
        self.assertNotIn("syntax error", r.stderr)

    def test_running_must_be_a_number(self):
        r = self.run_script("--running", "two")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--running", r.stderr)

    def test_trailing_option_without_value_reports_reason_instead_of_unbound_variable(self):
        r = self.run_script("--mode")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Reason: Option --mode requires a value.", r.stderr)
        self.assertNotIn("unbound variable", r.stderr)

    def test_no_flag_states_the_count_is_unknown_and_never_says_safe(self):
        r = self.run_script()
        self.assertIn("count unknown", r.stdout)
        self.assertNotIn("SAFE", r.stdout)

    def test_status_unknown_keeps_polling_and_only_warns_at_timeout(self):
        r = self.run_script("--running", "0", status="unknown", timeout=3, extra_env={"FAKE_NO_CLAIM": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("status unknown", r.stdout)
        self.assertNotIn("HANDOFF CONFIRMED", r.stdout)
        self.assertNotIn("Closing THIS tab", r.stdout)
        polls = [line for line in self.log.read_text().splitlines() if line.startswith("pane get")]
        self.assertGreaterEqual(len(polls), 3)

    def test_a_live_agent_without_a_claim_never_confirms_or_closes(self):
        for status in ("idle", "blocked", "working"):
            with self.subTest(status=status):
                r = self.run_script("--running", "0", status=status, timeout=1, extra_env={"FAKE_NO_CLAIM": "1"})
                self.assertEqual(r.returncode, 1)
                self.assertNotIn("HANDOFF CONFIRMED", r.stdout)
                self.assertNotIn("Closing THIS tab", r.stdout)

    def test_a_dead_agent_stops_waiting_early(self):
        r = self.run_script("--running", "0", status="exited", timeout=30, extra_env={"FAKE_NO_CLAIM": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("DO NOT CLOSE THIS TAB", r.stdout)

    def test_the_claim_confirms_whatever_the_pane_status_says(self):
        for status in ("unknown", "", "idle", "blocked", "working"):
            with self.subTest(status=status):
                self.reset_claim()
                r = self.run_script("--running", "1", status=status)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertRegex(r.stdout, r"HANDOFF CONFIRMED .{1,8}? \w+ is \w+ in tab")


    def test_auto_switches_claude_to_agy_yolo_with_argon_model_when_quota_is_low(self):
        import json
        quota_dir = Path(self.tmp.name) / "quota"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 5.0, "resets_at": 9999999999}],
        }))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan", "--no-yolo",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Auto-switching handoff to agy (yolo, model: gemini-4-neon-medium)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn("agy --dangerously-skip-permissions --model gemini-4-neon-medium -i", log_text)

    def test_agy_code_mode_uses_flash_high_model(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "agy", "--mode", "code",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        log_text = self.log.read_text()
        self.assertIn("agy --dangerously-skip-permissions --model gemini-4-hydrogen-high -i", log_text)

    def test_auto_uses_free_cloud_session_credits_from_claude_config(self):
        quota_dir = Path(self.tmp.name) / "quota_cloud"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 5.0, "resets_at": 9999999999}],
        }))
        (quota_dir / "codex-app-server.json").write_text(json.dumps({
            "provider": "codex",
            "windows": [
                {"kind": "five_hour", "remaining_percent": 93.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 99.0, "resets_at": 9999999999},
            ],
        }))
        claude_cfg = Path(self.tmp.name) / "claude.json"
        claude_cfg.write_text(json.dumps({
            "cachedUsageUtilization": {
                "utilization": {
                    "seven_day": {"utilization": 95, "resets_at": "2099-01-01T00:00:00+00:00"},
                    "iguana_necktie": {
                        "utilization": 0,
                        "resets_at": "2099-11-05T07:59:00+00:00",
                        "limit_dollars": 250,
                        "used_dollars": 0,
                        "remaining_dollars": 250,
                        "locked_reason": None,
                    },
                }
            }
        }))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
            "CLAUDE_CONFIG_FILE": str(claude_cfg),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "code", "--cloud",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("free Cloud Session Credit available ($250 left in iguana_necktie)", r.stdout)
        self.assertIn("Auto-switching handoff to claude --cloud (fallback: codex/gpt-6.1-terra)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn("CCR_ENABLE_BUNDLE=1 claude --dangerously-skip-permissions --model sonnet", log_text)
        self.assertIn("--forward-home-settings true --cloud", log_text)
        self.assertIn('codex --dangerously-bypass-approvals-and-sandbox -c model="gpt-6.1-terra" -c model_reasoning_effort="medium"', log_text)

    def test_auto_switches_claude_code_mode_to_codex_terra_when_quota_low_and_codex_high(self):
        quota_dir = Path(self.tmp.name) / "quota_codex"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 5.0, "resets_at": 9999999999}],
        }))
        (quota_dir / "codex-app-server.json").write_text(json.dumps({
            "provider": "codex",
            "windows": [
                {"kind": "five_hour", "remaining_percent": 93.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 99.0, "resets_at": 9999999999},
            ],
        }))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "code",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Auto-switching code handoff to codex (yolo, model: gpt-6.1-terra, effort: medium)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn('codex --dangerously-bypass-approvals-and-sandbox -c model="gpt-6.1-terra" -c model_reasoning_effort="medium"', log_text)

    def test_jev_assist_escalates_complex_review_and_picks_opus_on_cloud_credit(self):
        quota_dir = Path(self.tmp.name) / "quota_jev_plan"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 5.0, "resets_at": 9999999999}],
        }))
        claude_cfg = Path(self.tmp.name) / "claude_jev.json"
        claude_cfg.write_text(json.dumps({
            "cachedUsageUtilization": {
                "utilization": {
                    "iguana_necktie": {
                        "utilization": 0,
                        "resets_at": "2099-11-05T07:59:00+00:00",
                        "limit_dollars": 250,
                        "used_dollars": 0,
                        "remaining_dollars": 250,
                        "locked_reason": None,
                    },
                }
            }
        }))
        fake_jev = Path(self.tmp.name) / "bin" / "fake-jev"
        fake_jev.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'{\\n  "raw_route": "agy_argon",\\n  "route": "agy_argon",\\n  "route_confidence": 0.95,\\n  "is_reviewer_prob": 0.92,\\n  "cloud_compatible_prob": 0.94,\\n  "risky_surface_prob": 0.60,\\n  "complexity_score": 2.4\\n}\\n\'\n'
        )
        fake_jev.chmod(fake_jev.stat().st_mode | stat.S_IXUSR)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
            "CLAUDE_CONFIG_FILE": str(claude_cfg),
            "JEV_GATE_BIN": str(fake_jev),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "code",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Jev System-1 assist: route=agy_argon", r.stdout)
        self.assertIn("escalating mode to plan", r.stdout)
        self.assertIn("Auto-switching handoff to claude --cloud (fallback: agy/gemini-4-neon-medium)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn("CCR_ENABLE_BUNDLE=1 claude --dangerously-skip-permissions --model opus", log_text)

    def test_jev_assist_blocks_cloud_when_not_cloud_compatible_even_with_free_credit(self):
        quota_dir = Path(self.tmp.name) / "quota_jev_local"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 5.0, "resets_at": 9999999999}],
        }))
        claude_cfg = Path(self.tmp.name) / "claude_jev_local.json"
        claude_cfg.write_text(json.dumps({
            "cachedUsageUtilization": {
                "utilization": {
                    "iguana_necktie": {
                        "utilization": 0,
                        "resets_at": "2099-11-05T07:59:00+00:00",
                        "limit_dollars": 250,
                        "used_dollars": 0,
                        "remaining_dollars": 250,
                        "locked_reason": None,
                    },
                }
            }
        }))
        fake_jev = Path(self.tmp.name) / "bin" / "fake-jev-local"
        fake_jev.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'{\\n  "raw_route": "agy_argon",\\n  "route": "agy_argon",\\n  "route_confidence": 0.95,\\n  "is_reviewer_prob": 0.20,\\n  "cloud_compatible_prob": 0.10,\\n  "risky_surface_prob": 0.60,\\n  "complexity_score": 2.4\\n}\\n\'\n'
        )
        fake_jev.chmod(fake_jev.stat().st_mode | stat.S_IXUSR)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
            "CLAUDE_CONFIG_FILE": str(claude_cfg),
            "JEV_GATE_BIN": str(fake_jev),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("claude --cloud", r.stdout)
        self.assertIn("Auto-switching handoff to agy (yolo, model: gemini-4-neon-medium)", r.stdout)

    def test_jev_assist_switches_agy_coding_handoff_to_codex_terra_when_codex_quota_high(self):
        quota_dir = Path(self.tmp.name) / "quota_jev_code"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "codex-app-server.json").write_text(json.dumps({
            "provider": "codex",
            "windows": [
                {"kind": "five_hour", "remaining_percent": 93.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 99.0, "resets_at": 9999999999},
            ],
        }))
        fake_jev = Path(self.tmp.name) / "bin" / "fake-jev-code"
        fake_jev.write_text(
            "#!/usr/bin/env bash\n"
            'echo \'{"raw_route":"agy_flash","route":"agy_flash","route_confidence":0.97,"is_reviewer_prob":0.02,"risky_surface_prob":0.05,"complexity_score":1.4}\'\n'
        )
        fake_jev.chmod(fake_jev.stat().st_mode | stat.S_IXUSR)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
            "JEV_GATE_BIN": str(fake_jev),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "agy",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Jev System-1 assist: route=agy_flash", r.stdout)
        self.assertIn("Auto-switching handoff to codex (yolo, model: gpt-6.1-terra, effort: medium)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn('codex --dangerously-bypass-approvals-and-sandbox -c model="gpt-6.1-terra" -c model_reasoning_effort="medium"', log_text)

    def test_no_jev_and_no_quota_visible_supports_default_routing(self):
        empty_quota_dir = Path(self.tmp.name) / "empty_quota"
        empty_quota_dir.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(empty_quota_dir),
            "CLAUDE_CONFIG_FILE": str(empty_quota_dir / "missing-claude.json"),
            "JEV_GATE_BIN": str(empty_quota_dir / "missing-jev-gate"),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "agy", "--no-jev",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        log_text = self.log.read_text()
        self.assertIn("agy --dangerously-skip-permissions --model gemini-4-hydrogen-high -i", log_text)

    def test_no_jev_available_still_switches_agy_to_codex_when_agy_low_and_codex_high(self):
        quota_dir = Path(self.tmp.name) / "quota_no_jev"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "agy-statusline.observation.json").write_text(json.dumps({
            "windows": [
                {"kind": "five_hour", "remaining_percent": 80.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 15.0, "resets_at": 9999999999},
            ],
        }))
        (quota_dir / "codex-app-server.json").write_text(json.dumps({
            "windows": [
                {"kind": "five_hour", "remaining_percent": 90.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 75.0, "resets_at": 9999999999},
            ],
        }))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
            "JEV_GATE_BIN": str(quota_dir / "missing-jev-gate"),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "agy", "--no-jev",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Auto-switching handoff to codex (yolo, model: gpt-6.1-terra, effort: medium)", r.stdout)
        log_text = self.log.read_text()
        self.assertIn('codex --dangerously-bypass-approvals-and-sandbox -c model="gpt-6.1-terra" -c model_reasoning_effort="medium"', log_text)

    # --- workspace pinning -------------------------------------------------

    def create_args(self):
        return [l for l in self.log.read_text().splitlines() if l.startswith("tab create")]

    def test_the_tab_opens_in_the_callers_workspace_not_the_focused_one(self):
        r = self.run_script("--running", "1", extra_env={"HERDR_WORKSPACE_ID": "wParent"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--workspace wParent", self.create_args()[0])
        self.assertIn("📍 Workspace: wParent", r.stdout)

    def test_live_caller_beats_stale_env(self):
        r = self.run_script("--running", "0", extra_env={
            "HERDR_PANE_ID": "p1", "HERDR_WORKSPACE_ID": "wStale", "HERDR_TAB_ID": "tStale",
            "FAKE_CALLER_WS": "wLive", "FAKE_CALLER_TAB": "tLive"})
        self.assertIn("--workspace wLive", self.create_args()[0])
        self.assertIn("Closing THIS tab (tLive)", r.stdout)

    def test_env_is_the_fallback_when_the_live_lookup_returns_nothing(self):
        self.run_script("--running", "1", extra_env={"HERDR_PANE_ID": "p1", "HERDR_WORKSPACE_ID": "wEnv"})
        self.assertIn("--workspace wEnv", self.create_args()[0])

    def test_a_vanished_workspace_retries_once_and_warns(self):
        r = self.run_script("--running", "1", extra_env={"HERDR_WORKSPACE_ID": "wGone", "FAKE_WS_NOT_FOUND": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.create_args()), 2)
        self.assertNotIn("--workspace", self.create_args()[1])
        self.assertIn("wGone", r.stdout)
        self.assertIn("⚠️", r.stdout)

    def test_landing_in_another_workspace_warns(self):
        r = self.run_script("--running", "1", extra_env={"HERDR_WORKSPACE_ID": "wP", "FAKE_ACTUAL_WS": "wX"})
        self.assertIn("⚠️", r.stdout)
        self.assertIn("wX", r.stdout)
        self.assertNotIn("📍 Workspace", r.stdout)

    # --- focus policy ------------------------------------------------------

    def test_focus_follows_only_when_the_user_is_on_the_parent_tab(self):
        self.run_script("--running", "1", extra_env={"FAKE_SOURCE_FOCUSED": "true"})
        self.assertIn(" --focus", self.create_args()[-1])
        self.reset_claim()
        self.run_script("--running", "1", extra_env={"FAKE_SOURCE_FOCUSED": "false"})
        self.assertIn(" --no-focus", self.create_args()[-1])

    def test_explicit_no_focus_wins(self):
        self.run_script("--running", "1", "--no-focus", extra_env={"FAKE_SOURCE_FOCUSED": "true"})
        self.assertIn(" --no-focus", self.create_args()[0])

    # --- naming ------------------------------------------------------------

    def test_a_shell_parent_takes_the_doc_title_without_the_project(self):
        self.doc.write_text("# Handoff: repair the commit, then plan\n## 1\n## 4\n")
        self.run_script("--running", "1", extra_env={"HERDR_HANDOFF_LABEL_MAX": "80"})
        create = self.create_args()[0]
        self.assertIn("--label repair the commit ", create)
        self.assertNotIn(Path(self.tmp.name).name + " ·", create)

    def test_a_shell_parent_takes_the_topic(self):
        self.run_script("--running", "1", "--topic", "ship it")
        self.assertIn("--label ship it ", self.create_args()[0])

    def test_a_named_parent_keeps_its_name_over_the_topic(self):
        self.run_script("--running", "1", "--topic", "ship it", extra_env={"FAKE_SOURCE_LABEL": "Improve handoff tab names"})
        self.assertIn("--label Improve hand… #2 ", self.create_args()[0])

    def test_legacy_project_label_keeps_only_its_topic_and_counts_on(self):
        project = Path(self.tmp.name).name
        self.run_script("--running", "1", "--topic", "ship it", extra_env={"FAKE_SOURCE_LABEL": f"{project} · old #2"})
        self.assertIn("--label old #3 ", self.create_args()[0])

    def test_default_label_is_at_most_16_characters(self):
        self.run_script("--running", "1", extra_env={"FAKE_SOURCE_LABEL": "ABC123 T1 await MR reviews #4"})
        label = self.create_args()[0].split("--label ", 1)[1].rsplit(" --", 1)[0]
        self.assertLessEqual(len(label), 16, label)
        self.assertTrue(label.startswith("ABC123") and label.endswith(" #5"), label)

    def test_explicit_label_is_verbatim(self):
        self.run_script("--running", "1", "--label", "Exact Name")
        self.assertIn("--label Exact Name", self.create_args()[0])

    def test_claude_session_gets_the_same_name(self):
        self.run_script("--running", "1", "--label", "Exact Name")
        run = [l for l in self.log.read_text().splitlines() if l.startswith("pane run")][0]
        self.assertIn("--name 'Exact Name'", run)

    def test_an_ellipsis_label_reaches_the_launch_command_as_valid_utf8(self):
        self.run_script("--running", "1", extra_env={"FAKE_SOURCE_LABEL": "Improve handoff tab names"})
        run = [l for l in self.log.read_bytes().splitlines() if l.startswith(b"pane run")][0]
        self.assertIn("--name 'Improve hand… #2'", run.decode("utf-8"))

    def test_a_tab_kept_open_says_it_is_relaying(self):
        self.run_script("--running", "1", "--label", "Next")
        self.assertIn("tab rename t1 ⏳ relay → Next", self.log.read_text())

    def test_a_closing_tab_is_not_renamed(self):
        self.run_script("--running", "0")
        self.assertNotIn("tab rename", self.log.read_text())

    def test_dry_run_reports_label_and_workspace(self):
        r = self.run_script("--dry-run", "--label", "L", extra_env={"HERDR_WORKSPACE_ID": "wP"})
        self.assertIn("TAB_LABEL=L", r.stdout)
        self.assertIn("TARGET_WORKSPACE=wP", r.stdout)
        self.assertFalse(self.log.exists() and self.create_args())

    def prompt_text(self):
        return Path(str(self.doc)[:-3] + ".prompt.txt").read_text()

    def test_core_note_named_in_the_doc_is_pasted_into_the_child_prompt(self):
        note = Path(self.tmp.name) / "core-notes" / "repo--stream.md"
        note.parent.mkdir()
        note.write_text("## Goal\n- owner said: keep the frame\n## Checklist\n- [ ] step 4\n")
        self.doc.write_text(f"# Handoff: x\n**Core note:** `{note}`\n## 1\n## 4\n")
        r = self.run_script("--running", "1")
        self.assertNotIn("no '**Core note:**", r.stderr)
        prompt = self.prompt_text()
        self.assertIn(f"BEGIN SESSION CORE NOTE ({note})", prompt)
        self.assertIn("owner said: keep the frame", prompt)
        self.assertGreater(prompt.index("BEGIN SESSION CORE NOTE"), prompt.index("END HANDOFF DOCUMENT"))

    def test_missing_core_note_line_or_file_warns_and_adds_nothing(self):
        for body in ("# Handoff: x\n## 1\n## 4\n", "# Handoff: x\n**Core note:** `/nonexistent/note.md`\n## 1\n## 4\n"):
            self.reset_claim()
            self.doc.write_text(body)
            r = self.run_script("--running", "1")
            self.assertIn("no '**Core note:** <path>' line", r.stderr)
            self.assertNotIn("SESSION CORE NOTE", self.prompt_text())

    def test_oversized_core_note_is_capped_in_the_prompt(self):
        note = Path(self.tmp.name) / "big.md"
        note.write_text("k" * 9000 + "TAIL")
        self.doc.write_text(f"# Handoff: x\n**Core note:** {note}\n## 1\n## 4\n")
        self.run_script("--running", "1")
        self.assertNotIn("TAIL", self.prompt_text())

    def test_doc_larger_than_6144_bytes_emits_warning(self):
        self.doc.write_text("# Handoff: x\n## 1\n## 4\n" + ("x" * 6500) + "\n")
        r = self.run_script("--running", "1")
        self.assertIn("⚠️  Handoff doc is", r.stderr)
        self.assertIn("target <= 4096-6144", r.stderr)

    def test_doc_over_10kb_is_refused_before_any_change(self):
        body = "# Handoff: x\n## 1\n## 4\n" + ("x" * 10300) + "\n"
        self.doc.write_text(body)
        r = self.run_script("--running", "1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("handoff_too_large", self.ledger.read_text())
        self.assertIn("hard cap 10240 B", r.stderr)
        self.assertEqual(self.doc.read_text(), body)
        self.assertFalse(self.log.exists() and any(l.startswith("tab create") for l in self.log.read_text().splitlines()))

    def test_force_spawns_an_oversized_doc(self):
        self.doc.write_text("# Handoff: x\n## 1\n## 4\n" + ("x" * 10300) + "\n")
        r = self.run_script("--running", "1", "--force")
        self.assertNotIn("handoff_too_large", r.stderr)
        self.assertTrue(self.tab_create_line())

    def test_dry_run_only_warns_about_an_oversized_doc(self):
        body = "# Handoff: x\n## 1\n## 4\n" + ("x" * 10300) + "\n"
        self.doc.write_text(body)
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("over the 10240 B hard cap", r.stderr)
        self.assertEqual(self.doc.read_text(), body)

    def test_large_core_note_is_compacted_to_newest_active_lines(self):
        note = Path(self.tmp.name) / "core.md"
        key = "".join(f"- (2026-11-{i % 28 + 1:02d}) key {i} " + "k" * 100 + "\n" for i in range(60))
        note.write_text("# Core Note: x\n## Goal\n- the goal\n## Key\n" + key + "## Checklist\n- [x] finished\n- [ ] still open\n")
        self.doc.write_text(f"# Handoff: x\n**Core note:** `{note}`\n## 1\n## 4\n")
        self.run_script("--running", "1")
        prompt = self.prompt_text()
        block = prompt[prompt.index("BEGIN SESSION CORE NOTE"):prompt.index("END SESSION CORE NOTE")]
        self.assertLessEqual(len(block.encode()), 2500 + 400)
        for want in ("- the goal", "key 59 ", "- [ ] still open", "omitted/completed lines"):
            self.assertIn(want, block)
        self.assertNotIn("- [x] finished", block)

    def test_doc_referencing_raw_transcript_jsonl_emits_warning(self):
        self.doc.write_text("# Handoff: x\n## 1\n## 4\nCheck logs in ~/.gemini/antigravity-cli/brain/123/.system_generated/logs/transcript.jsonl\n")
        r = self.run_script("--running", "1")
        self.assertIn("⚠️  Handoff doc references raw transcript JSONL logs", r.stderr)

    def test_prompt_txt_contains_turn_1_cold_start_discipline(self):
        self.doc.write_text("# Handoff: x\n## 1\n## 4\n")
        self.run_script("--running", "1")
        prompt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn("15K tokens", prompt)
        self.assertIn("If the claim succeeds, run Section 4.1", prompt)
        self.assertIn("continue in the same turn", prompt)
        self.assertNotIn("ONLY in Turn 1", prompt)
        self.assertIn("Do NOT speculatively bulk-read", prompt)
        self.assertIn("3. NEVER call read_file/Read on raw transcript*.jsonl logs", prompt)
        self.assertIn("4. Use 'graft ask' / 'graft skeleton' and bounded line ranges before opening source files", prompt)

    # --- claim normalisation -----------------------------------------------

    def test_placeholder_is_filled_in_the_doc_and_the_prompt(self):
        self.doc.write_text("# Handoff: x\nmkdir \"<this-file's-own-absolute-path>.claim\"\n## 1\n## 4\n")
        self.run_script("--running", "1")
        self.assertIn(f'mkdir "{self.doc}.claim"', self.doc.read_text())
        self.assertNotIn("<this-file", self.doc.read_text())
        self.assertNotIn("<this-file", self.doc.with_suffix(".prompt.txt").read_text())

    def test_a_missing_claim_section_is_inserted_after_the_title(self):
        self.doc.write_text("# Handoff: x\n## 1. Main\n## 4. Next\n")
        self.run_script("--running", "1")
        lines = self.doc.read_text().splitlines()
        self.assertEqual(lines[0], "# Handoff: x")
        self.assertIn("## 0. Claim This Handoff", self.doc.read_text())
        self.assertIn(f'mkdir "{self.doc}.claim"', self.doc.with_suffix(".prompt.txt").read_text())

    def test_a_doc_that_only_mentions_claims_still_gets_section_0(self):
        self.doc.write_text("# Handoff: x\nThe old.claim dirs in /tmp need review.\n## 1\n## 4\n")
        self.run_script("--running", "1")
        self.assertIn(f'mkdir "{self.doc}.claim"', self.doc.read_text())

    def test_a_doc_already_carrying_its_real_path_is_left_alone(self):
        body = f'# Handoff: x\nmkdir "{self.doc}.claim"\n## 1\n## 4\n'
        self.doc.write_text(body)
        self.run_script("--running", "1")
        self.assertEqual(self.doc.read_text(), body)

    def test_shell_and_replacement_metacharacters_survive_the_rewrite(self):
        tricky = 'a & b \\\\ c $(rm -rf /) `id` $HOME %s \\1 "q" \'s\'\n'
        self.doc.write_text(f"# Handoff: x\n<this-file's-own-absolute-path>.claim\n{tricky}## 1\n## 4\n")
        self.run_script("--running", "1")
        self.assertIn(tricky, self.doc.read_text())
        self.assertIn(tricky, self.doc.with_suffix(".prompt.txt").read_text())

    def test_dry_run_leaves_the_doc_byte_identical(self):
        original = "# Handoff: x\nno claim <this-file's-own-absolute-path>\n"
        self.doc.write_text(original)
        self.run_script("--dry-run")
        self.assertEqual(self.doc.read_text(), original)

    def test_an_already_claimed_doc_refuses_to_spawn(self):
        claim = Path(f"{self.doc}.claim")
        claim.mkdir()
        (claim / "owner").write_text("someone pid 1\n")
        r = self.run_script("--running", "0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("already claimed", (r.stdout + r.stderr).lower())
        self.assertIn("someone pid 1", r.stdout + r.stderr)
        self.assertEqual(self.create_args() if self.log.exists() else [], [])

    # --- robustness --------------------------------------------------------

    def test_a_stopped_server_is_not_mistaken_for_a_running_one(self):
        env = {"FAKE_SERVER_STATUS": "status: not running"}
        r = self.run_script("--running", "0", extra_env=env)
        self.assertFalse(self.create_args() if self.log.exists() else [])
        self.assertNotIn("Creating Herdr tab", r.stdout)

    def test_a_failed_tab_create_reports_the_doc_and_exits_1(self):
        r = self.run_script("--running", "0", extra_env={"FAKE_CREATE_FAIL": "1"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("❌", r.stderr)
        self.assertIn("Reason:", r.stderr)
        self.assertIn("boom: no", r.stderr)
        self.assertIn(str(self.doc), r.stderr)
        row = self.ledger_rows()[0]
        self.assertEqual(row["outcome"], "tab_create_failed")
        self.assertIn("boom: no", row["reason"])

    def test_a_failed_pane_run_reports_the_doc_and_exits_1(self):
        r = self.run_script(
            "--running", "0",
            extra_env={"FAKE_RUN_FAIL": "1", "FAKE_RUN_ERR": "argument 4 is not valid UTF-8"},
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("❌", r.stderr)
        self.assertIn("Reason:", r.stderr)
        self.assertIn("argument 4 is not valid UTF-8", r.stderr)
        self.assertNotIn("Closing THIS tab", r.stdout)
        row = self.ledger_rows()[0]
        self.assertEqual(row["outcome"], "pane_run_failed")
        self.assertIn("argument 4 is not valid UTF-8", row["reason"])

    def test_unclaimed_handoff_captures_child_pane_output_and_logs_reason(self):
        r = self.run_script(
            "--running", "0", status="blocked", timeout=1,
            extra_env={
                "FAKE_NO_CLAIM": "1",
                "FAKE_PANE_READ": "Allow Bash(mkdir /tmp/handoff.claim)? [y/N]\nWaiting for permission",
            },
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("Reason:", r.stdout)
        self.assertIn("Child pane output", r.stdout)
        self.assertIn("Waiting for permission", r.stdout)
        row = self.ledger_rows()[0]
        self.assertEqual(row["outcome"], "unclaimed")
        self.assertIn("Waiting for permission", row["reason"])

    def run_without_cwd(self, *args, extra_env=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE", "ANTIGRAVITY", "AGY", "CODEX", "OPENCODE", "CURSOR", "GEMINI"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working", "T3CODE_HOME": self.tmp.name, "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2", "HERDR_HANDOFF_LEDGER": str(self.ledger),
        })
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan", "--multiplexer", "herdr",
             "--dry-run", *args],
            capture_output=True, text=True, env=env, timeout=60, cwd="/",
        )

    def test_doc_worktree_header_sets_the_cwd(self):
        target = Path(self.tmp.name) / "wt"
        target.mkdir()
        self.doc.write_text(f"# Handoff: x\n**Worktree:** `{target}` | **Branch:** `b`\n")
        self.assertIn(f"TARGET_CWD={target}", self.run_without_cwd().stdout)

    def test_doc_repo_header_sets_the_cwd(self):
        target = Path(self.tmp.name) / "repo"
        target.mkdir()
        self.doc.write_text(f"# Handoff: x\n**Repo:** `{target}` | **Branch:** `b`\n")
        self.assertIn(f"TARGET_CWD={target}", self.run_without_cwd().stdout)

    def test_explicit_cwd_beats_the_doc(self):
        target = Path(self.tmp.name) / "wt"
        target.mkdir()
        self.doc.write_text(f"# Handoff: x\n**Worktree:** `{target}`\n")
        self.assertIn("TARGET_CWD=/tmp", self.run_without_cwd("--cwd", "/tmp").stdout)

    def test_a_missing_or_placeholder_doc_path_is_ignored(self):
        for value in ("/no/such/dir", "<path>"):
            with self.subTest(value=value):
                self.doc.write_text(f"# Handoff: x\n**Worktree:** `{value}`\n")
                self.assertIn("TARGET_CWD=/\n", self.run_without_cwd().stdout)

    # --- root-folder hoisting (never spawn into a subfolder / worktree) ---

    def _init_git_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        git = lambda *a: subprocess.run(["git", "-C", str(path), *a], check=True, capture_output=True, text=True)
        git("init", "-q")
        (path / "README.md").write_text("# repo\n")
        git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        return path

    def test_doc_nested_claude_worktree_hoists_to_main_repo_root_and_notes_active_subdir(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        wt = repo / ".claude" / "worktrees" / "F-021-maple-quarter"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat/F-021", str(wt)],
            check=True, capture_output=True, text=True,
        )
        self.doc.write_text(f"# Handoff: Build F-021\n**Worktree:** `{wt}` | **Branch:** `feat/F-021`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)
        self.assertNotIn(f"TARGET_CWD={wt}", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(str(wt), prompt_txt)
        self.assertIn(f'cd "{wt}"', prompt_txt)

    def test_doc_git_subdirectory_hoists_to_main_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        sub = repo / "web" / "src"
        sub.mkdir(parents=True)
        self.doc.write_text(f"# Handoff: UI fix\n**Worktree:** `{sub}` | **Branch:** `main`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{sub}"', prompt_txt)

    def test_explicit_cwd_in_git_subfolder_or_worktree_also_hoists_to_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "ps-skills")
        wt = repo / ".claude" / "worktrees" / "_release"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "release/1.12", str(wt)],
            check=True, capture_output=True, text=True,
        )
        r = self.run_without_cwd("--cwd", str(wt))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{wt}"', prompt_txt)

    def test_sibling_git_worktree_hoists_to_main_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "ps-skills")
        hotfix_wt = Path(self.tmp.name) / "ps-skills-hotfix-trust"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "hotfix/trust", str(hotfix_wt)],
            check=True, capture_output=True, text=True,
        )
        self.doc.write_text(f"# Handoff: Hotfix\n**Worktree:** `{hotfix_wt}` | **Branch:** `hotfix/trust`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo.resolve()}\n", r.stdout.replace(str(repo), str(repo.resolve())))
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{hotfix_wt}"', prompt_txt)

    def test_parent_herdr_pane_workspace_repos_stops_at_child_git_repo_root(self):
        ws_root = Path(self.tmp.name) / "workspace" / "repos"
        child_repo = self._init_git_repo(ws_root / "joy-companion")
        wt = child_repo / ".claude" / "worktrees" / "F-162"
        subprocess.run(
            ["git", "-C", str(child_repo), "worktree", "add", "-q", "-b", "feat/F-162", str(wt)],
            check=True, capture_output=True, text=True,
        )
        self.doc.write_text(f"# Handoff: Companion\n**Worktree:** `{wt}` | **Branch:** `feat/F-162`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd(extra_env={
            "HERDR_PANE_ID": "p1",
            "FAKE_CALLER_WS": "w3",
            "FAKE_CALLER_TAB": "t1",
            "FAKE_CALLER_CWD": str(ws_root),
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        # Must stop at the child Git repo root (trusted across Codex/Claude/AGY), never over-hoisting to workspace/repos.
        self.assertIn(f"TARGET_CWD={child_repo}\n", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{wt}"', prompt_txt)

    def test_non_git_parent_herdr_pane_hoists_non_git_subfolder_unless_cross_workspace(self):
        proj = Path(self.tmp.name) / "non-git-vault"
        sub = proj / "inbox" / "drafts"
        sub.mkdir(parents=True)
        self.doc.write_text(f"# Handoff: Vault\n**Worktree:** `{sub}`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd(extra_env={
            "HERDR_PANE_ID": "p1",
            "FAKE_CALLER_WS": "w3",
            "FAKE_CALLER_TAB": "t1",
            "FAKE_CALLER_CWD": str(proj),
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={proj}\n", r.stdout)
        # Cross-workspace override (`HANDOFF_WORKSPACE`) must NOT let caller pane cwd swallow unrelated non-git folder
        r_cross = self.run_without_cwd(extra_env={
            "HERDR_PANE_ID": "p1",
            "FAKE_CALLER_WS": "w3",
            "FAKE_CALLER_TAB": "t1",
            "FAKE_CALLER_CWD": str(proj),
            "HANDOFF_WORKSPACE": "other",
        })
        self.assertEqual(r_cross.returncode, 0, r_cross.stderr)
        self.assertIn(f"TARGET_CWD={sub}\n", r_cross.stdout)

    def test_explicit_cwd_repo_root_preserves_doc_worktree_and_retry_after_claim_injection(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        wt = repo / ".claude" / "worktrees" / "F-021-maple-quarter"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat/F-021", str(wt)],
            check=True, capture_output=True, text=True,
        )
        # Simulate a doc that ALREADY had the 9-line Section 0 Claim block injected before **Worktree:**
        self.doc.write_text(
            "# Handoff: Retry F-021\n\n"
            "## 0. Claim This Handoff (run this FIRST, before reading further)\n"
            "```bash\n"
            f'mkdir "{self.doc}.claim" 2>/dev/null && echo CLAIMED\n'
            "```\n"
            "If it prints `ALREADY CLAIMED`: STOP.\n"
            "If it prints `CLAIMED`: proceed to section 1.\n\n"
            f"**Worktree:** `{wt}` | **Branch:** `feat/F-021`\n"
            "## 1. Main\n## 4. Next\n"
        )
        r = self.run_without_cwd("--cwd", str(repo))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{wt}"', prompt_txt)

    def test_non_git_nested_claude_marker_walks_up_to_outermost_project_root(self):
        proj = Path(self.tmp.name) / "non-git-studio"
        sub = proj / "phase0" / "renders"
        (proj / "phase0" / ".claude").mkdir(parents=True)
        sub.mkdir(parents=True)
        (proj / "CLAUDE.md").write_text("# outer studio\n")
        self.doc.write_text(f"# Handoff: Render\n**Worktree:** `{sub}`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={proj}\n", r.stdout)

    def test_relative_cwd_and_cdpath_normalize_cleanly_to_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        sub = repo / "web" / "src"
        sub.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working", "T3CODE_HOME": self.tmp.name, "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2", "HERDR_HANDOFF_LEDGER": str(self.ledger),
            "CDPATH": f"/tmp:{self.tmp.name}",
        })
        self.doc.write_text("# Handoff: Rel\n## 1. Main\n## 4. Next\n")
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan",
             "--multiplexer", "herdr", "--dry-run", "--cwd", "web/src"],
            capture_output=True, text=True, env=env, timeout=60, cwd=str(repo),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo.resolve()}\n", r.stdout)
        prompt_txt = self.doc.with_suffix(".prompt.txt").read_text()
        self.assertIn(f'cd "{sub.resolve()}"', prompt_txt)

    def test_graft_seed_only_runs_for_linked_worktree_not_plain_repo_subdirectory(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        (repo / "graft").mkdir()
        sub = repo / "web" / "src"
        sub.mkdir(parents=True)
        wt = repo / ".claude" / "worktrees" / "F-021"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat/F-021", str(wt)],
            check=True, capture_output=True, text=True,
        )
        (wt / "web" / "src").mkdir(parents=True)
        graft_log = Path(self.tmp.name) / "graft.log"
        fake_graft = Path(self.tmp.name) / "bin" / "graft"
        fake_graft.write_text(f"#!/usr/bin/env bash\npwd >> '{graft_log}'\n")
        fake_graft.chmod(0o755)

        # Case 1: plain subdirectory inside main repo -> must NOT run graft build
        self.doc.write_text(f"# Handoff: Plain sub\n**Worktree:** `{sub}`\n## 1. Main\n## 4. Next\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working", "HERDR_TAB_ID": "t1", "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2", "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_HANDOFF_LEDGER": str(self.ledger),
        })
        r1 = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan",
             "--multiplexer", "herdr", "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60, cwd="/",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertNotIn("Seeding graft", r1.stdout)
        self.assertFalse(graft_log.exists())

        # Case 2: subdirectory inside a linked worktree lacking graft/ -> seeds at worktree top-level
        shutil.rmtree(f"{self.doc}.claim", ignore_errors=True)
        self.doc.write_text(f"# Handoff: WT sub\n**Worktree:** `{wt / 'web' / 'src'}`\n## 1. Main\n## 4. Next\n")
        r2 = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan",
             "--multiplexer", "herdr", "--running", "1"],
            capture_output=True, text=True, env=env, timeout=60, cwd="/",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("Seeding graft", r2.stdout)

    def test_parent_herdr_pane_stuck_in_claude_worktree_self_heals_to_main_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        wt_old = repo / ".claude" / "worktrees" / "F-020"
        wt_new = repo / ".claude" / "worktrees" / "F-021"
        for b, w in (("feat/F-020", wt_old), ("feat/F-021", wt_new)):
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "-q", "-b", b, str(w)],
                check=True, capture_output=True, text=True,
            )
        self.doc.write_text(f"# Handoff: F-021\n**Worktree:** `{wt_new}` | **Branch:** `feat/F-021`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd(extra_env={
            "HERDR_PANE_ID": "p1",
            "FAKE_CALLER_WS": "wG",
            "FAKE_CALLER_TAB": "tX",
            "FAKE_CALLER_CWD": str(wt_old),
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)

    def test_parent_herdr_pane_at_home_or_slash_does_not_swallow_repo_root(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        self.doc.write_text(f"# Handoff: Root\n**Repo:** `{repo}` | **Branch:** `main`\n## 1. Main\n## 4. Next\n")
        for generic_parent in ("/", os.path.expanduser("~"), "/tmp"):
            with self.subTest(generic_parent=generic_parent):
                r = self.run_without_cwd(extra_env={
                    "HERDR_PANE_ID": "p1",
                    "FAKE_CALLER_WS": "wG",
                    "FAKE_CALLER_TAB": "t1",
                    "FAKE_CALLER_CWD": generic_parent,
                })
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(f"TARGET_CWD={repo}\n", r.stdout)

    def test_non_git_subfolder_with_workspace_marker_hoists_to_project_root(self):
        proj = Path(self.tmp.name) / "non-git-studio"
        sub = proj / "phase0" / "renders"
        sub.mkdir(parents=True)
        (proj / "CLAUDE.md").write_text("# studio\n")
        self.doc.write_text(f"# Handoff: Render\n**Worktree:** `{sub}`\n## 1. Main\n## 4. Next\n")
        r = self.run_without_cwd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={proj}\n", r.stdout)

    def test_allow_subdir_preserves_subfolder_when_explicitly_opted_in(self):
        repo = self._init_git_repo(Path(self.tmp.name) / "joy-quest")
        sub = repo / "web"
        sub.mkdir()
        r = self.run_without_cwd("--cwd", str(sub), "--allow-subdir")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TARGET_CWD={sub}\n", r.stdout)

    def test_doc_lint_warns_on_stderr_but_never_blocks(self):
        self.doc.write_text("# Handoff: x\n" + "y" * 8000 + "\n")
        r = self.run_script("--running", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("## 1", r.stderr)
        self.assertIn("## 4", r.stderr)
        self.assertIn("bytes", r.stderr)

    def test_drift_warning_counts_commits_the_install_is_missing(self):
        repo = Path(self.tmp.name) / "repo"
        scripts = repo / "skills" / "handoff" / "scripts"
        scripts.mkdir(parents=True)
        copy = scripts / SCRIPT.name
        copy.write_text(SCRIPT.read_text())
        (scripts / "handoff_label.py").write_text((SCRIPT.parent / "handoff_label.py").read_text())
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
        git("init", "-q")
        git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
        (scripts / "new.txt").write_text("x")
        git("add", ".")
        git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("reset", "-q", "--hard", "HEAD~1")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({"PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
                    "FAKE_STATUS": "working", "HERDR_TAB_ID": "t1", "T3CODE_HOME": self.tmp.name,
                    "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2", "FAKE_CLAIM_DIR": f"{self.doc}.claim",
                    "HERDR_HANDOFF_LEDGER": str(self.ledger)})
        r = subprocess.run(["bash", str(copy), str(self.doc), "--kind", "claude", "--mode", "plan",
                            "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertIn("1 commit", r.stdout + r.stderr)
        self.assertIn("origin/main", r.stdout + r.stderr)

    def test_no_drift_warning_outside_a_git_checkout(self):
        scripts = Path(self.tmp.name) / "plain"
        scripts.mkdir()
        copy = scripts / SCRIPT.name
        copy.write_text(SCRIPT.read_text())
        (scripts / "handoff_label.py").write_text((SCRIPT.parent / "handoff_label.py").read_text())
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR", "T3", "CLAUDE"))}
        env.update({"PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}", "FAKE_LOG": str(self.log),
                    "FAKE_STATUS": "working", "HERDR_TAB_ID": "t1", "T3CODE_HOME": self.tmp.name,
                    "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2", "FAKE_CLAIM_DIR": f"{self.doc}.claim",
                    "HERDR_HANDOFF_LEDGER": str(self.ledger)})
        r = subprocess.run(["bash", str(copy), str(self.doc), "--kind", "claude", "--mode", "plan",
                            "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("origin/main", r.stdout + r.stderr)

    # --- placement next to the parent -------------------------------------

    def fake_socket(self, reply=None):
        """A Unix socket that records each request line and answers with `reply`."""
        d = tempfile.mkdtemp(prefix="hs", dir="/tmp")  # macOS caps socket paths at 104 bytes
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "s")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(4)
        server.settimeout(10)
        self.addCleanup(server.close)
        requests = []

        def serve():
            try:
                while True:
                    conn, _ = server.accept()
                    with conn:
                        data = b""
                        while b"\n" not in data:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data += chunk
                        requests.append(json.loads(data.split(b"\n", 1)[0]))
                        answer = reply or {"id": requests[-1]["id"], "result": {"type": "tab_list", "tabs": []}}
                        conn.sendall((json.dumps(answer) + "\n").encode())
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        return path, requests

    def tabs(self, *ids):
        return json.dumps({"result": {"tabs": [{"tab_id": t} for t in ids]}})

    def test_new_tab_moves_to_the_slot_after_its_parent(self):
        path, requests = self.fake_socket()
        r = self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": path, "FAKE_TAB_LIST": self.tabs("t0", "t1", "t5", "t9")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(requests, [{"id": "handoff-tab-move", "method": "tab.move",
                                     "params": {"tab_id": "t9", "insert_index": 2}}])
        self.assertIn("Placed next to the parent", r.stdout)
        self.assertIn("tab list --workspace wP", self.log.read_text())

    def test_no_move_when_already_next_to_the_parent(self):
        path, requests = self.fake_socket()
        self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": path, "FAKE_TAB_LIST": self.tabs("t0", "t1", "t9")})
        self.assertEqual(requests, [])

    def test_no_move_when_the_parent_is_in_another_workspace(self):
        path, requests = self.fake_socket()
        self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": path, "FAKE_TAB_LIST": self.tabs("t0", "t9")})
        self.assertEqual(requests, [])

    def test_a_failed_move_warns_and_the_handoff_still_confirms(self):
        path, requests = self.fake_socket(reply={"id": "x", "error": {"code": "tab_move_failed", "message": "no"}})
        r = self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": path, "FAKE_TAB_LIST": self.tabs("t1", "t5", "t9")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(requests), 1)
        self.assertIn("Tab left at the end: tab.move failed", r.stdout)
        self.assertIn("tab_move_failed", r.stdout)
        self.assertIn("HANDOFF CONFIRMED", r.stdout)

    def test_a_new_tab_in_front_of_its_parent_lands_right_after_it(self):
        path, requests = self.fake_socket()
        self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": path, "FAKE_TAB_LIST": self.tabs("t9", "t0", "t1", "t5")})
        # Removing t9 from slot 0 shifts t1 to slot 1, so "right after t1" is slot 2.
        self.assertEqual([r["params"] for r in requests], [{"tab_id": "t9", "insert_index": 2}])

    def test_an_unset_socket_path_warns_without_trying_to_move(self):
        r = self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "FAKE_TAB_LIST": self.tabs("t1", "t5", "t9")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HERDR_SOCKET_PATH is not set", r.stdout)
        self.assertIn("HANDOFF CONFIRMED", r.stdout)

    def test_a_missing_socket_warns_and_the_handoff_still_confirms(self):
        r = self.run_script("--running", "1", extra_env={
            "HERDR_WORKSPACE_ID": "wP", "HERDR_SOCKET_PATH": "/tmp/no-such-herdr.sock",
            "FAKE_TAB_LIST": self.tabs("t1", "t5", "t9")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tab left at the end", r.stdout)
        self.assertIn("HANDOFF CONFIRMED", r.stdout)

    # --- ledger ------------------------------------------------------------

    def ledger_rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def test_ledger_records_a_claimed_handoff(self):
        self.run_script("--running", "1", "--label", "L", extra_env={"HERDR_WORKSPACE_ID": "wP"})
        row = self.ledger_rows()[0]
        self.assertEqual(row["outcome"], "claimed")
        self.assertEqual((row["label"], row["tab"], row["source_tab"]), ("L", "t9", "t1"))
        self.assertEqual((row["workspace_expected"], row["workspace_actual"]), ("wP", "wP"))
        self.assertIsInstance(row["confirm_secs"], int)

    def test_ledger_records_an_unclaimed_handoff(self):
        self.run_script("--running", "0", timeout=1, extra_env={"FAKE_NO_CLAIM": "1"})
        self.assertEqual(self.ledger_rows()[0]["outcome"], "unclaimed")

    def test_unwritable_ledger_does_not_change_the_result(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("")
        r = self.run_script("--running", "1", extra_env={"HERDR_HANDOFF_LEDGER": f"{blocker}/x/ledger.jsonl"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HANDOFF CONFIRMED", r.stdout)

    # --- session agent + model + effort derivation -------------------------

    def _clean_env(self, extra_env=None):
        stripped_prefixes = ("HERDR", "T3", "CLAUDE", "ANTIGRAVITY", "AGY", "CODEX", "OPENCODE", "CURSOR", "GEMINI")
        env = {k: v for k, v in os.environ.items() if not k.startswith(stripped_prefixes)}
        empty_quota = Path(self.tmp.name) / "isolated_quota"
        empty_quota.mkdir(parents=True, exist_ok=True)
        env.update({
            "PATH": f"{Path(self.tmp.name) / 'bin'}:{env['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_STATUS": "working",
            "HERDR_TAB_ID": "t1",
            "T3CODE_HOME": self.tmp.name,
            "HERDR_HANDOFF_CONFIRM_TIMEOUT": "2",
            "FAKE_CLAIM_DIR": f"{self.doc}.claim",
            "HERDR_HANDOFF_LEDGER": str(self.ledger),
            "HERDR_PLUGIN_STATE_DIR": str(empty_quota),
            "CLAUDE_CONFIG_FILE": str(empty_quota / "no-claude.json"),
            "JEV_GATE_BIN": str(empty_quota / "no-jev"),
            "HERDR_HANDOFF_TEST_SESSION": "1",
        })
        env.update(extra_env or {})
        return env

    def _make_agy_session(self, conv_id="conv-carbon-1", planner_models=("gemini-4-carbon-medium",), settings_change=None):
        app_dir = Path(self.tmp.name) / "agy-app"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>hello</USER_REQUEST>"})]
        for m in planner_models:
            lines.append(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "model": m, "input_tokens": 1000}))
        if settings_change:
            lines.append(json.dumps({
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": (
                    "<USER_REQUEST>handoff</USER_REQUEST>\n"
                    "<USER_SETTINGS_CHANGE>\n"
                    f"The user changed setting `Model Selection` from None to {settings_change}. "
                    "No need to comment on this change if the user doesn't ask about it. "
                    "If reporting what model you are, please use a human readable name instead of the exact string.\n"
                    "</USER_SETTINGS_CHANGE>"
                ),
            }))
        (logs_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n")
        return {
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_APP_DATA_DIR": str(app_dir),
            "ANTIGRAVITY_CONVERSATION_ID": conv_id,
        }

    def test_agy_session_carbon_medium_derives_agent_and_model_by_default(self):
        agy_env = self._make_agy_session(planner_models=("gemini-4-argon-medium", "gemini-4-carbon-medium"))
        # Also simulate high codex quota to verify active AGY Carbon Medium session is NOT hijacked to codex
        quota_dir = Path(self.tmp.name) / "isolated_quota"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "codex-app-server.json").write_text(json.dumps({
            "windows": [
                {"kind": "five_hour", "remaining_percent": 95.0, "resets_at": 9999999999},
                {"kind": "weekly", "remaining_percent": 95.0, "resets_at": 9999999999},
            ],
        }))
        # Run with NO --kind, NO --mode, NO --model: must derive agy + gemini-4-carbon-medium!
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        log_text = self.log.read_text()
        self.assertIn("agy --dangerously-skip-permissions --model gemini-4-carbon-medium -i", log_text)
        self.assertIn("from calling session", r.stdout)

        # Even when --mode plan or --mode code is passed without --model, calling session's Carbon Medium wins!
        for mode in ("plan", "code"):
            with self.subTest(mode=mode):
                self.reset_claim()
                self.log.unlink(missing_ok=True)
                rm = subprocess.run(
                    ["bash", str(SCRIPT), str(self.doc), "--kind", "agy", "--mode", mode,
                     "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
                    capture_output=True, text=True, env=self._clean_env(agy_env), timeout=60,
                )
                self.assertEqual(rm.returncode, 0, rm.stderr)
                self.assertIn("agy --dangerously-skip-permissions --model gemini-4-carbon-medium -i", self.log.read_text())

    def test_agy_human_display_names_and_settings_change_normalize_cleanly(self):
        # 1) <USER_SETTINGS_CHANGE> after last planner turn wins and normalizes "Gemini 4 Carbon (Medium)"
        agy_env = self._make_agy_session(
            planner_models=("gemini-4-argon-medium",),
            settings_change="Gemini 4 Carbon (Medium)",
        )
        r1 = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=30,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("AGENT_KIND=agy\n", r1.stdout)
        self.assertIn("RESOLVED_MODEL=gemini-4-carbon-medium\n", r1.stdout)
        self.assertIn("MODEL_SOURCE=calling session\n", r1.stdout)

        # 2) Explicit human-readable --model "Carbon Medium" normalizes to gemini-4-carbon-medium
        r2 = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "agy", "--model", "Carbon Medium",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(), timeout=30,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("RESOLVED_MODEL=gemini-4-carbon-medium\n", r2.stdout)
        self.assertIn("MODEL_SOURCE=--model\n", r2.stdout)

        # 3) Dotted display names ("Gemini 3.8 Flash (High)", "Claude Opus 5.5 (Medium)") do not truncate at '.'
        for display, expected in (
            ("Gemini 3.8 Flash (High)", "gemini-3.8-flash-high"),
            ("Claude Opus 5.5 (Medium)", "claude-opus-5-5-medium"),
        ):
            with self.subTest(display=display):
                env_dot = self._make_agy_session(planner_models=("gemini-4-carbon-medium",), settings_change=display)
                rd = subprocess.run(
                    ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
                    capture_output=True, text=True, env=self._clean_env(env_dot), timeout=30,
                )
                self.assertEqual(rd.returncode, 0, rd.stderr)
                self.assertIn(f"RESOLVED_MODEL={expected}\n", rd.stdout)

    def test_fable_carries_over_and_shell_unsafe_effort_is_blocked_and_agy_effort_carries_over(self):
        # 1) Active claude-fable-5-2 session carries over claude-fable-5-2 (and explicit --model "Claude Fable 5.2" works)
        cfg = Path(self.tmp.name) / "claude-fable-cfg"
        proj = cfg / "projects" / "-repo"
        proj.mkdir(parents=True)
        sid = "sid-fable-1"
        (proj / f"{sid}.jsonl").write_text(
            json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "claude-opus-5-5"}}) + "\n" +
            json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "claude-fable-5-2"}}) + "\n"
        )
        env_c = self._clean_env({"CLAUDE_CONFIG_DIR": str(cfg), "CLAUDE_CODE_SESSION_ID": sid, "CLAUDE_EFFORT": "medium"})
        rc = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env_c, timeout=60,
        )
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("claude --dangerously-skip-permissions --model claude-fable-5-2 --effort medium --name", self.log.read_text())

        rf = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--model", "Claude Fable 5.2",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(), timeout=30,
        )
        self.assertEqual(rf.returncode, 0, rf.stderr)
        self.assertIn("RESOLVED_MODEL=claude-fable-5-2\n", rf.stdout)

        # 2) Shell-unsafe --effort or doc **Effort:** is rejected cleanly
        self.reset_claim()
        self.log.unlink(missing_ok=True)
        re_bad = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "codex", "--effort", 'high"; touch /tmp/pwn #',
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(), timeout=30,
        )
        self.assertEqual(re_bad.returncode, 1)
        self.assertIn("Invalid --effort", re_bad.stderr)

        # 3) AGY_EFFORT carries over to `agy --effort`
        agy_env = self._make_agy_session(planner_models=("gemini-pro-orchestrator",))
        agy_env["AGY_EFFORT"] = "high"
        ra = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=60,
        )
        self.assertEqual(ra.returncode, 0, ra.stderr)
        self.assertIn("agy --dangerously-skip-permissions --model gemini-pro-orchestrator --effort high -i", self.log.read_text())

        # 4) Cross-agent --kind codex ignores doc **Agent:** `agy` | **Model:** `gemini-4-carbon-medium`
        self.doc.write_text("# Handoff: x\n**Agent:** `agy` | **Model:** `gemini-4-carbon-medium`\n## 1. Main\n## 4. Next\n")
        rx = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "codex", "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(), timeout=30,
        )
        self.assertEqual(rx.returncode, 0, rx.stderr)
        self.assertIn("RESOLVED_MODEL=gpt-6.1-terra\n", rx.stdout)

        # 5) Quota auto-switch from claude (CLAUDE_EFFORT=auto) -> agy clears incompatible effort & sets MODEL_SOURCE=quota-switch
        quota_dir = Path(self.tmp.name) / "quota_eff_switch"
        quota_dir.mkdir(parents=True, exist_ok=True)
        (quota_dir / "claude-statusline.json").write_text(json.dumps({
            "provider": "claude",
            "windows": [{"kind": "weekly", "remaining_percent": 2.0, "resets_at": 9999999999}],
        }))
        env_qs = self._clean_env({
            "CLAUDE_CONFIG_DIR": str(cfg),
            "CLAUDE_CODE_SESSION_ID": sid,
            "CLAUDE_EFFORT": "auto",
            "HERDR_PLUGIN_STATE_DIR": str(quota_dir),
        })
        rqs = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "claude", "--mode", "plan",
             "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=env_qs, timeout=30,
        )
        self.assertEqual(rqs.returncode, 0, rqs.stderr)
        self.assertIn("AGENT_KIND=agy\n", rqs.stdout)
        self.assertIn("RESOLVED_MODEL=gemini-4-neon-medium\n", rqs.stdout)
        self.assertIn("MODEL_SOURCE=quota-switch\n", rqs.stdout)
        self.assertIn("RESOLVED_EFFORT=default\n", rqs.stdout)

    def test_claude_session_derives_agent_model_and_effort_via_herdr_pane_or_env(self):
        cfg = Path(self.tmp.name) / "claude-cfg"
        proj = cfg / "projects" / "-repo"
        proj.mkdir(parents=True)
        sid = "51fd63d4-d46d-4b80-9ae5-4255e7704be5"
        (proj / f"{sid}.jsonl").write_text(
            json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "claude-sonnet-5-5"}}) + "\n" +
            json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "claude-opus-5-5"}}) + "\n" +
            json.dumps({"type": "assistant", "isSidechain": False, "message": {"model": "<synthetic>"}}) + "\n"
        )
        # Case A: CLAUDE_CODE_SESSION_ID is NOT set, derived via Herdr live pane agent_session!
        env_pane = self._clean_env({
            "CLAUDE_CONFIG_DIR": str(cfg),
            "CLAUDE_EFFORT": "medium",
            "HERDR_PANE_ID": "p1",
            "FAKE_CALLER_WS": "w3",
            "FAKE_CALLER_TAB": "t1",
            "FAKE_CALLER_AGENT": "claude",
            "FAKE_CALLER_SESSION": sid,
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env_pane, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude --dangerously-skip-permissions --model claude-opus-5-5 --effort medium --name", self.log.read_text())

    def test_named_codex_model_without_effort_uses_codex_config(self):
        self.doc.write_text("# Handoff: x\n**Agent:** `codex` | **Model:** `gpt-6.2-astra`\n## 1\n## 4\n")
        result = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name],
            capture_output=True, text=True, env=self._clean_env(), timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = self.log.read_text()
        self.assertIn('model="gpt-6.2-astra"', launch)
        self.assertNotIn('model_reasoning_effort=', launch)

    def test_codex_session_derives_agent_model_and_effort_by_default(self):
        codex_dir = Path(self.tmp.name) / "codex-sessions" / "2026" / "11" / "17"
        codex_dir.mkdir(parents=True)
        tid = "01a1e572-ca2e-7ee0-9ecb-1a9db3fbc48c"
        (codex_dir / f"rollout-2026-11-17T00-41-07-{tid}.jsonl").write_text(
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.4", "effort": "high"}}) + "\n"
        )
        env_codex = self._clean_env({
            "CODEX_THREAD_ID": tid,
            "CODEX_SESSIONS_DIR": str(Path(self.tmp.name) / "codex-sessions"),
        })
        r = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--running", "1"],
            capture_output=True, text=True, env=env_codex, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('codex --dangerously-bypass-approvals-and-sandbox -c model="gpt-5.4" -c model_reasoning_effort="high"', self.log.read_text())

    def test_precedence_explicit_beats_doc_beats_session_and_cross_agent_does_not_leak_model(self):
        agy_env = self._make_agy_session(planner_models=("gemini-4-carbon-medium",))
        # Doc **Model:** beats calling session
        self.doc.write_text("# Handoff: x\n**Agent:** `agy` | **Model:** `gemini-4-argon-high`\n## 1. Main\n## 4. Next\n")
        r_doc = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=30,
        )
        self.assertIn("RESOLVED_MODEL=gemini-4-argon-high\n", r_doc.stdout)
        self.assertIn("MODEL_SOURCE=doc\n", r_doc.stdout)

        # Explicit --model beats doc **Model:**
        r_exp = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--model", "carbon-low", "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=30,
        )
        self.assertIn("RESOLVED_MODEL=gemini-4-carbon-low\n", r_exp.stdout)
        self.assertIn("MODEL_SOURCE=--model\n", r_exp.stdout)

        # Cross-agent (--kind codex from an agy session, with plain doc) does NOT leak gemini-4-carbon-medium to codex
        self.doc.write_text("# Handoff: x\n## 1. Main\n## 4. Next\n")
        r_cross = subprocess.run(
            ["bash", str(SCRIPT), str(self.doc), "--kind", "codex", "--multiplexer", "herdr", "--cwd", self.tmp.name, "--dry-run"],
            capture_output=True, text=True, env=self._clean_env(agy_env), timeout=30,
        )
        self.assertIn("AGENT_KIND=codex\n", r_cross.stdout)
        self.assertIn("RESOLVED_MODEL=gpt-6.1-terra\n", r_cross.stdout)


if __name__ == "__main__":
    unittest.main()
