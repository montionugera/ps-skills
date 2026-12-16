"""Deterministic tests for Turn Health telemetry rollup and OpenBot Dashboard Page contract."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ROLLUP_BIN = REPO_ROOT / "bin" / "turn-gate-rollup"
if str(REPO_ROOT / "scripts" / "turn_gate") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "turn_gate"))

import rollup  # noqa: E402


def _make_codex_db(path: Path, threads: list[tuple[str, str, int]], edges: list[tuple[str, str, str]]) -> Path:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                rollout_path TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE thread_spawn_edges (
                parent_thread_id TEXT NOT NULL,
                child_thread_id TEXT NOT NULL PRIMARY KEY,
                status TEXT NOT NULL
            )
            """
        )
        conn.executemany("INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, ?)", threads)
        conn.executemany(
            "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, ?)",
            edges,
        )
        conn.commit()
    return path


def _make_openbot_db(path: Path, rows: list[tuple[str, str, str, str]]) -> Path:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(
            """
            CREATE TABLE task_sessions (
                task_key TEXT NOT NULL,
                session_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (task_key, session_id)
            )
            """
        )
        conn.executemany(
            "INSERT INTO task_sessions (task_key, session_id, provider, last_seen_at) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    return path


def _write_jsonl(path: Path, items: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(item) for item in items) + "\n", encoding="utf-8")
    return path


def test_missing_sources_report_na_never_fabricated_zero(tmp_path: Path) -> None:
    openbot_db = _make_openbot_db(
        tmp_path / "agent-data.db",
        [
            ("TASK-1", "agy-s1", "agy", "2026-12-14T11:00:00Z"),
            ("TASK-2", "agy-s2", "agy", "2026-12-10T11:00:00Z"),
            ("TASK-3", "cl-s1", "claude", "2026-12-14T11:30:00Z"),
        ],
    )
    payload = rollup.build_dashboard_payload(
        events_path=tmp_path / "nonexistent.jsonl",
        labels_path=tmp_path / "no-labels.jsonl",
        codex_state_db=tmp_path / "no-state.sqlite",
        openbot_db=openbot_db,
        window_hours=24,
        now_iso="2026-12-14T12:00:00Z",
    )
    assert payload["schema_version"] == rollup.SCHEMA_VERSION
    assert payload["alerts"]["badge"] == "OK"
    for prov in ("claude", "codex", "agy"):
        m = payload["providers"][prov]
        assert m["turn_level_source_proven"] is False
        assert m["stall_rate"] == "N/A"
        assert m["fp_rate"] == "N/A"
        assert m["block_loop_count"] == "N/A"
        assert m["aios_or_trust_error_count"] == "N/A"
        assert m["denominators"]["non_compaction_user_turns"] == "N/A"
        assert m["denominators"]["unlabeled_count"] == "N/A"

    assert payload["providers"]["codex"]["active_session_children_total"] == "N/A"
    assert payload["providers"]["agy"]["session_level"] == {
        "total_sessions": 2,
        "window_sessions": 1,
        "source_proven": True,
    }
    assert payload["pre_enforce_gate"]["eligible_for_enforce"] is False
    assert payload["pre_enforce_gate"]["status"] == "hold_log_only"


def test_dedup_zero_raw_text_and_unverifiable_compaction_stays_na(tmp_path: Path) -> None:
    secret_prompt = "RAW_USER_PROMPT_MUST_NEVER_APPEAR_999"
    secret_reply = "RAW_ASSISTANT_REPLY_MUST_NEVER_APPEAR_888"
    event = {
        "ts": "2026-12-14T11:00:00Z",
        "provider": "codex",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "session_id": "sess-no-rollout",
        "turn_id": "turn-1",
        "hook_pass": 1,
        "mode": "log_only",
        "decision": "allow",
        "would_block": True,
        "reason_code": "announce_without_tool",
        "active_session_children": 0,
        "stop_hook_active": False,
        # Injected forbidden raw text fields
        "raw_prompt": secret_prompt,
        "last_assistant_message": secret_reply,
    }
    # Duplicate the exact same (provider, session_id, turn_id, hook_pass) twice
    events_path = _write_jsonl(tmp_path / "events.jsonl", [event, dict(event)])
    c1_rollout = _write_jsonl(
        tmp_path / "c1.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}],
    )
    c2_rollout = _write_jsonl(
        tmp_path / "c2.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}],
    )
    c3_done = _write_jsonl(
        tmp_path / "c3-done.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1"}},
        ],
    )
    codex_db = _make_codex_db(
        tmp_path / "state_5.sqlite",
        threads=[
            ("sess-no-rollout", str(tmp_path / "missing-rollout.jsonl"), 0),
            ("child-open", str(c1_rollout), 0),
            ("child-arch", str(c2_rollout), 1),
            ("child-completed", str(c3_done), 0),
        ],
        edges=[
            ("sess-no-rollout", "child-open", "open"),
            ("sess-no-rollout", "child-arch", "open"),
            ("sess-no-rollout", "child-completed", "open"),
        ],
    )

    p1 = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=None,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    p2 = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=None,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    assert p1 == p2  # deterministic across re-runs
    assert p1["meta"]["total_deduped_events"] == 1
    assert p1["meta"]["duplicates_dropped"] == 1

    codex = p1["providers"]["codex"]
    assert codex["active_session_children_total"] == 1  # archived child excluded
    assert codex["compaction_source_proven"] is False
    assert codex["denominators"]["compaction_turns_excluded"] == "N/A"
    assert codex["denominators"]["non_compaction_user_turns"] == "N/A"
    assert codex["stall_rate"] == "N/A"
    assert codex["denominators"]["total_would_block_or_block"] == 1
    assert codex["denominators"]["unlabeled_count"] == 1
    assert codex["fp_rate"] == "N/A"  # incomplete labels -> fail-closed N/A

    dumped = json.dumps(p1) + "\n" + rollup.format_summary(p1)
    assert secret_prompt not in dumped
    assert secret_reply not in dumped


def test_verified_compaction_exclusion_labels_and_alert_badges(tmp_path: Path) -> None:
    rollout_file = tmp_path / "rollout-sess-1.jsonl"
    rollout_lines = [
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-2"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-3"}},
        {"type": "event_msg", "payload": {"type": "contextCompaction", "turn_id": "t-compact"}},
    ]
    _write_jsonl(rollout_file, rollout_lines)
    codex_db = _make_codex_db(
        tmp_path / "state_5.sqlite",
        threads=[("sess-1", str(rollout_file), 0)],
        edges=[],
    )
    events = [
        {
            "ts": "2026-12-14T11:01:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "sess-1",
            "turn_id": "t-1",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": True,
            "reason_code": "announce_without_tool",
            "active_session_children": 0,
            "stop_hook_active": False,
        },
        {
            "ts": "2026-12-14T11:02:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "sess-1",
            "turn_id": "t-2",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "clean",
            "active_session_children": 0,
            "stop_hook_active": False,
        },
        {
            "ts": "2026-12-14T11:03:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "sess-1",
            "turn_id": "t-3",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "clean",
            "active_session_children": 0,
            "stop_hook_active": False,
        },
        {
            "ts": "2026-12-14T11:04:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "sess-1",
            "turn_id": "t-compact",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "clean",
            "active_session_children": 0,
            "stop_hook_active": False,
        },
    ]
    events_path = _write_jsonl(tmp_path / "events.jsonl", events)
    labels_path = _write_jsonl(
        tmp_path / "labels.jsonl",
        [
            {
                "provider": "codex",
                "session_id": "sess-1",
                "turn_id": "t-1",
                "hook_pass": 1,
                "label": "tp",
                "label_source": "human",
            }
        ],
    )

    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=labels_path,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    codex = payload["providers"]["codex"]
    assert codex["compaction_source_proven"] is True
    assert codex["denominators"]["compaction_turns_excluded"] == 1
    assert codex["denominators"]["non_compaction_user_turns"] == 3
    assert codex["denominators"]["true_stalls"] == 1
    assert codex["denominators"]["unlabeled_count"] == 0
    assert codex["stall_rate"] == round(1 / 3, 6)
    assert codex["fp_rate"] == 0.0
    # 33.3% > 15% triggers ALERT badge
    assert payload["alerts"]["badge"] == "ALERT"
    assert "codex:stall_rate_gt_15pct" in payload["alerts"]["reasons"]


def test_block_loop_and_error_alerts_plus_pre_enforce_gate_thresholds(tmp_path: Path) -> None:
    events = [
        {
            "ts": "2026-12-14T11:00:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "s-loop",
            "turn_id": "t-loop",
            "hook_pass": 2,
            "mode": "enforce",
            "decision": "block",
            "would_block": True,
            "reason_code": "announce_without_tool",
            "active_session_children": 0,
            "stop_hook_active": True,
        },
        {
            "ts": "2026-12-14T11:05:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "s-err",
            "turn_id": "t-err",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "adapter_error_fail_open",
            "active_session_children": 0,
            "stop_hook_active": False,
        },
    ]
    events_path = _write_jsonl(tmp_path / "events.jsonl", events)
    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=None,
        codex_state_db=None,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    assert payload["alerts"]["badge"] == "ALERT"
    assert "codex:block_loop_gt_0" in payload["alerts"]["reasons"]
    assert "codex:aios_or_trust_error_gt_0" in payload["alerts"]["reasons"]
    assert payload["pre_enforce_gate"]["status"] == "stop_and_rollback"
    assert payload["pre_enforce_gate"]["eligible_for_enforce"] is False

    # Direct threshold checks on evaluate_pre_enforce_gate
    base_codex = {
        "fp_rate": 0.03,
        "block_loop_count": 0,
        "aios_or_trust_error_count": 0,
        "denominators": {
            "total_would_block_or_block": 100,
            "unlabeled_count": 0,
            "non_compaction_user_turns": 25,
        },
    }
    tune = rollup.evaluate_pre_enforce_gate(
        base_codex, headless_hook_proof=True, zero_aios_regression_proof=True
    )
    assert tune["status"] == "tune_patterns_log_only"
    assert tune["eligible_for_enforce"] is False

    ready_codex = {**base_codex, "fp_rate": 0.01}
    ready = rollup.evaluate_pre_enforce_gate(
        ready_codex, headless_hook_proof=True, zero_aios_regression_proof=True
    )
    assert ready["status"] == "ready_for_audy_gate"
    assert ready["eligible_for_enforce"] is True

    # Fail-closed when proofs are missing even if metrics pass
    no_proof = rollup.evaluate_pre_enforce_gate(
        ready_codex, headless_hook_proof=False, zero_aios_regression_proof=True
    )
    assert no_proof["status"] == "hold_log_only"
    assert no_proof["eligible_for_enforce"] is False


def test_cli_json_and_summary_output_deterministic(tmp_path: Path) -> None:
    out_file = tmp_path / "turn-health.json"
    proc_json = subprocess.run(
        [
            sys.executable,
            str(ROLLUP_BIN),
            "--events-jsonl",
            str(tmp_path / "missing.jsonl"),
            "--labels-jsonl",
            str(tmp_path / "missing-labels.jsonl"),
            "--codex-state-db",
            str(tmp_path / "missing.sqlite"),
            "--openbot-db",
            str(tmp_path / "missing-ob.db"),
            "--now",
            "2026-12-14T12:00:00Z",
            "--format",
            "json",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["surface"] == "openbot.dashboard_page"
    assert data["providers"]["agy"]["stall_rate"] == "N/A"

    proc_sum = subprocess.run(
        [
            sys.executable,
            str(ROLLUP_BIN),
            "--events-jsonl",
            str(tmp_path / "missing.jsonl"),
            "--labels-jsonl",
            str(tmp_path / "missing-labels.jsonl"),
            "--codex-state-db",
            str(tmp_path / "missing.sqlite"),
            "--openbot-db",
            str(tmp_path / "missing-ob.db"),
            "--now",
            "2026-12-14T12:00:00Z",
            "--format",
            "summary",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_sum.returncode == 0, proc_sum.stderr
    assert "Turn Health (24h)" in proc_sum.stdout
    assert "N/A" in proc_sum.stdout


def test_compacted_without_turn_id_returns_na_never_zero(tmp_path: Path) -> None:
    rollout_file = tmp_path / "rollout-unattributed.jsonl"
    _write_jsonl(
        rollout_file,
        [
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1"}},
            {"type": "compacted", "payload": {"message": "summary"}},
        ],
    )
    codex_db = _make_codex_db(
        tmp_path / "state_5.sqlite",
        threads=[("sess-u", str(rollout_file), 0)],
        edges=[],
    )
    events_path = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-14T11:00:00Z",
                "provider": "codex",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "session_id": "sess-u",
                "turn_id": "t-1",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": False,
                "reason_code": "clean",
                "active_session_children": 0,
                "stop_hook_active": False,
            }
        ],
    )
    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=None,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    codex = payload["providers"]["codex"]
    assert codex["compaction_source_proven"] is False
    assert codex["denominators"]["compaction_turns_excluded"] == "N/A"
    assert codex["denominators"]["non_compaction_user_turns"] == "N/A"
    assert codex["stall_rate"] == "N/A"


def test_unknown_provider_malformed_lines_archived_parents_and_distinct_fail_open_errors(tmp_path: Path) -> None:
    c1_rollout = _write_jsonl(
        tmp_path / "c1.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}],
    )
    c2_rollout = _write_jsonl(
        tmp_path / "c2.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}],
    )
    codex_db = _make_codex_db(
        tmp_path / "state_5.sqlite",
        threads=[
            ("parent-archived", str(tmp_path / "p1.jsonl"), 1),
            ("child-of-archived", str(c1_rollout), 0),
            ("parent-live", str(tmp_path / "p2.jsonl"), 0),
            ("child-of-live", str(c2_rollout), 0),
        ],
        edges=[
            ("parent-archived", "child-of-archived", "open"),
            ("parent-live", "child-of-live", "open"),
        ],
    )
    events_path = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-14T11:00:00Z",
                "provider": "cursor",  # unknown provider must NOT roll into codex
                "session_id": "cur-1",
                "turn_id": "t-1",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": True,
                "reason_code": "announce_without_tool",
                "active_session_children": 0,
                "stop_hook_active": False,
            },
            {
                "ts": "2026-12-14T11:01:00Z",
                "provider": "codex",
                "session_id": "s-bad",
                "turn_id": "t-bad",
                "hook_pass": "not-an-int",  # malformed int must be skipped cleanly
            },
            {
                "ts": "2026-12-14T11:02:00Z",
                "provider": "codex",
                "session_id": "",
                "turn_id": "",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": False,
                "reason_code": "adapter_error_fail_open",
                "active_session_children": 0,
                "stop_hook_active": False,
            },
            {
                "ts": "2026-12-14T11:03:00Z",
                "provider": "codex",
                "session_id": "",
                "turn_id": "",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": False,
                "reason_code": "adapter_error_fail_open",
                "active_session_children": 0,
                "stop_hook_active": False,
            },
        ],
    )
    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=None,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    assert payload["meta"]["unknown_provider_events_ignored"] == 1
    assert payload["meta"]["invalid_lines_skipped"] == 1
    codex = payload["providers"]["codex"]
    assert codex["active_session_children_total"] == 1  # excludes archived parent's edge
    assert codex["aios_or_trust_error_count"] == 2  # distinct empty-turn fail-open errors preserved
    assert codex["denominators"]["total_would_block_or_block"] == 0  # cursor event did not pollute codex



def test_dedup_preserves_trust_error_and_rejects_unverified_label_source(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    labels_path = tmp_path / "labels.jsonl"
    _write_jsonl(
        events_path,
        [
            {
                "ts": "2026-12-14T11:00:00Z",
                "provider": "codex",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "session_id": "s-err",
                "turn_id": "t-1",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": False,
                "reason_code": "trust_skip_error",
                "active_session_children": 0,
                "stop_hook_active": False,
            },
            {
                "ts": "2026-12-14T11:00:05Z",
                "provider": "codex",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "session_id": "s-err",
                "turn_id": "t-1",
                "hook_pass": 1,
                "mode": "log_only",
                "decision": "allow",
                "would_block": True,
                "reason_code": "announce_without_tool",
                "active_session_children": 0,
                "stop_hook_active": False,
            },
        ],
    )
    # Invalid label_source must be rejected (not coerced to "human")
    _write_jsonl(
        labels_path,
        [
            {
                "provider": "codex",
                "session_id": "s-err",
                "turn_id": "t-1",
                "hook_pass": 1,
                "label": "fp",
                "label_source": "auto_untrusted",
            }
        ],
    )
    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=labels_path,
        codex_state_db=None,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
    )
    codex = payload["providers"]["codex"]
    assert codex["aios_or_trust_error_count"] == 1
    assert codex["denominators"]["labeled_count"] == 0
    assert codex["denominators"]["unlabeled_count"] == 1
    assert codex["fp_rate"] == "N/A"
    assert codex["denominators"]["true_stalls"] == "N/A"
    assert codex["stall_rate"] == "N/A"


def test_task_started_only_stays_na_and_duplicate_trust_error_dedups_to_one(tmp_path: Path) -> None:
    rollout_file = tmp_path / "rollout-started-only.jsonl"
    _write_jsonl(
        rollout_file,
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": f"t-{i}"}} for i in range(20)],
    )
    codex_db = _make_codex_db(
        tmp_path / "state_5.sqlite",
        threads=[("sess-start", str(rollout_file), 0)],
        edges=[],
    )
    events = []
    for i in range(19):
        events.append({
            "ts": f"2026-12-14T11:{i:02d}:00Z",
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "session_id": "sess-start",
            "turn_id": f"t-{i}",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "clean",
            "active_session_children": 0,
            "stop_hook_active": False,
        })
    events.append({
        "ts": "2026-12-14T11:19:00Z",
        "provider": "codex",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "session_id": "sess-start",
        "turn_id": "t-19",
        "hook_pass": 1,
        "mode": "log_only",
        "decision": "allow",
        "would_block": True,
        "reason_code": "announce_without_tool",
        "active_session_children": 0,
        "stop_hook_active": False,
    })
    dup_err = {
        "ts": "2026-12-14T11:19:05Z",
        "provider": "codex",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "session_id": "sess-start",
        "turn_id": "t-19",
        "hook_pass": 1,
        "mode": "log_only",
        "decision": "allow",
        "would_block": False,
        "reason_code": "trust_skip_error",
        "active_session_children": 0,
        "stop_hook_active": False,
    }
    events.extend([dup_err, dict(dup_err)])

    events_path = tmp_path / "events.jsonl"
    labels_path = tmp_path / "labels.jsonl"
    _write_jsonl(events_path, events)
    _write_jsonl(
        labels_path,
        [{
            "provider": "codex",
            "session_id": "sess-start",
            "turn_id": "t-19",
            "hook_pass": 1,
            "label": "tp",
            "label_source": "human",
        }],
    )
    payload = rollup.build_dashboard_payload(
        events_path=events_path,
        labels_path=labels_path,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
        headless_hook_proof=True,
        zero_aios_regression_proof=True,
    )
    codex = payload["providers"]["codex"]
    assert codex["compaction_source_proven"] is False
    assert codex["denominators"]["non_compaction_user_turns"] == "N/A"
    assert codex["denominators"]["compaction_turns_excluded"] == "N/A"
    assert codex["stall_rate"] == "N/A"
    assert codex["aios_or_trust_error_count"] == 1
    assert payload["pre_enforce_gate"]["eligible_for_enforce"] is False
    assert payload["pre_enforce_gate"]["status"] == "stop_and_rollback"

    # Without trust_skip_error, 20 task_started-only turns MUST still hold_log_only (never eligible_for_enforce)
    events_no_err = [e for e in events if e["reason_code"] != "trust_skip_error"]
    events_no_err_path = tmp_path / "events-no-err.jsonl"
    _write_jsonl(events_no_err_path, events_no_err)
    payload2 = rollup.build_dashboard_payload(
        events_path=events_no_err_path,
        labels_path=labels_path,
        codex_state_db=codex_db,
        openbot_db=None,
        now_iso="2026-12-14T12:00:00Z",
        headless_hook_proof=True,
        zero_aios_regression_proof=True,
    )
    assert payload2["providers"]["codex"]["compaction_source_proven"] is False
    assert payload2["providers"]["codex"]["denominators"]["non_compaction_user_turns"] == "N/A"
    assert payload2["pre_enforce_gate"]["eligible_for_enforce"] is False
    assert payload2["pre_enforce_gate"]["status"] == "hold_log_only"
