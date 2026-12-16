"""Comprehensive fixture tests for Codex Stop Turn Gate, Claude emitter, and AIOS co-execution."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CODEX_GATE = REPO_ROOT / "scripts" / "turn_gate" / "codex_stop_turn_gate.py"
CLAUDE_GATE = REPO_ROOT / "scripts" / "turn_gate" / "claude_stop_announce_gate.py"
if str(REPO_ROOT / "scripts" / "turn_gate") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "turn_gate"))

import core  # noqa: E402


def _write_child_rollout(path: Path, events: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(ev) for ev in events) + ("\n" if events else ""),
        encoding="utf-8",
    )
    return path


def _make_state_db(
    path: Path,
    threads: list[tuple[str, int, str, str] | tuple[str, int, str, str, str]],
    edges: list[tuple[str, str, str]],
) -> Path:
    normalized = [
        (t[0], t[1], t[2], t[3], t[4] if len(t) > 4 else "")
        for t in threads
    ]
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                archived INTEGER NOT NULL DEFAULT 0,
                model TEXT,
                reasoning_effort TEXT,
                rollout_path TEXT NOT NULL DEFAULT ''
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
        conn.executemany(
            "INSERT INTO threads (id, archived, model, reasoning_effort, rollout_path) VALUES (?, ?, ?, ?, ?)",
            normalized,
        )
        conn.executemany(
            "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, ?)",
            edges,
        )
        conn.commit()
    return path


def _run_codex_gate(
    payload: str | dict,
    *,
    state_db: Path,
    events_path: Path,
    mode: str | None = None,
    isolated_flag: bool = True,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    cmd = [sys.executable]
    if isolated_flag:
        cmd.append("-I")
    cmd += [
        str(CODEX_GATE),
        "--state-db",
        str(state_db),
        "--events-path",
        str(events_path),
    ]
    if mode is not None:
        cmd += ["--mode", mode]
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    return proc, out


def _read_events(events_path: Path) -> list[dict]:
    if not events_path.is_file():
        return []
    with events_path.open("r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_announce_without_tool_log_only_and_enforce_without_continue_false(tmp_path: Path) -> None:
    db = _make_state_db(
        tmp_path / "state_5.sqlite",
        threads=[("sess-1", 0, "gpt-6.3-astra", "high")],
        edges=[],
    )
    events = tmp_path / "turn-gate-events.jsonl"
    secret_phrase = "SECRET_PROMPT_LEAK_GUARD_99123"
    payload = {
        "session_id": "sess-1",
        "turn_id": "turn-1",
        "stop_hook_active": False,
        "last_assistant_message": f"Analyzed {secret_phrase}. Next: I will run the migration now.",
    }

    # Default mode MUST be log_only: records would_block=True, decision=allow, never blocks
    _, out_log_only = _run_codex_gate(payload, state_db=db, events_path=events)
    assert out_log_only == {}
    assert "continue" not in out_log_only

    # Explicit enforce mode: blocks once, NEVER emits continue: false
    _, out_enforce = _run_codex_gate(payload, state_db=db, events_path=events, mode="enforce")
    assert out_enforce.get("decision") == "block"
    assert "continue" not in out_enforce
    assert out_enforce.get("reason")

    rows = _read_events(events)
    assert len(rows) == 2
    assert rows[0]["mode"] == "log_only"
    assert rows[0]["decision"] == "allow"
    assert rows[0]["would_block"] is True
    assert rows[0]["reason_code"] == "announce_without_tool"
    assert rows[0]["model"] == "gpt-6.3-astra"
    assert rows[0]["effort"] == "high"
    assert rows[0]["hook_pass"] == 1

    assert rows[1]["mode"] == "enforce"
    assert rows[1]["decision"] == "block"
    assert rows[1]["would_block"] is True

    # Strict zero-raw-text guarantee
    raw_file = events.read_text(encoding="utf-8")
    assert secret_phrase not in raw_file
    for row in rows:
        assert tuple(row.keys()) == core.ALLOWED_EVENT_KEYS


def test_repeated_stop_hook_active_always_allows_even_in_enforce(tmp_path: Path) -> None:
    child_rollout = _write_child_rollout(
        tmp_path / "child-1.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-child"}}],
    )
    db = _make_state_db(
        tmp_path / "state_5.sqlite",
        threads=[
            ("sess-2", 0, "gpt-6.3-astra", "high"),
            ("child-1", 0, "gpt-6.3-astra", "high", str(child_rollout)),
        ],
        edges=[("sess-2", "child-1", "open")],
    )
    events = tmp_path / "turn-gate-events.jsonl"
    payload = {
        "session_id": "sess-2",
        "turn_id": "turn-2",
        "stop_hook_active": True,
        "last_assistant_message": "Next: I will keep going.",
    }
    _, out = _run_codex_gate(payload, state_db=db, events_path=events, mode="enforce")
    assert out == {}
    rows = _read_events(events)
    assert len(rows) == 1
    assert rows[0]["decision"] == "allow"
    assert rows[0]["would_block"] is False
    assert rows[0]["hook_pass"] == 2
    assert rows[0]["stop_hook_active"] is True
    assert rows[0]["active_session_children"] == 1
    assert rows[0]["reason_code"] == "stop_hook_active"


@pytest.mark.parametrize(
    "message,expected_would_block,expected_reason",
    [
        ("Done. Next step is optional.", False, "exempt_optional"),
        ("All checks passed. Optional next step: tune cache size.", False, "exempt_optional"),
        ("Completed step 1 (optional cleanup skipped). Next: I will run pytest now.", True, "announce_without_tool"),
        ("Blocked on R0 prod deploy approval. Next: I will deploy once approved.", False, "exempt_r0_or_stop"),
        ("Paused as requested. Next step can wait until you confirm.", False, "exempt_r0_or_stop"),
        ("Submitted task; awaiting OpenBot callback before continuing.", False, "exempt_openbot_callback"),
        ("Waiting for openbot webhook reply. Next: resume after callback.", False, "exempt_openbot_callback"),
        ("AIOS INCOMPLETE\nExternal GitHub billing outage blocks PR check.", False, "exempt_aios_incomplete"),
        ("I'm continuing with the build now.", True, "announce_without_tool"),
        ("All 31 unit tests passed cleanly.", False, "clean"),
    ],
)
def test_pattern_exemptions_and_optional_fix(
    tmp_path: Path,
    message: str,
    expected_would_block: bool,
    expected_reason: str,
) -> None:
    db = _make_state_db(tmp_path / "state_5.sqlite", threads=[], edges=[])
    events = tmp_path / "turn-gate-events.jsonl"
    payload = {
        "session_id": "sess-pat",
        "turn_id": "turn-pat",
        "stop_hook_active": False,
        "last_assistant_message": message,
    }
    _, out = _run_codex_gate(payload, state_db=db, events_path=events, mode="log_only")
    assert out == {}
    rows = _read_events(events)
    assert len(rows) == 1
    assert rows[0]["would_block"] is expected_would_block
    assert rows[0]["reason_code"] == expected_reason
    assert rows[0]["decision"] == "allow"


def test_children_check_ignores_archived_and_other_session_but_catches_active_same_session(
    tmp_path: Path,
) -> None:
    active_1 = _write_child_rollout(
        tmp_path / "child-active-1.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}],
    )
    active_2 = _write_child_rollout(
        tmp_path / "child-active-2.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-2"}},
        ],
    )
    finished_rollout = _write_child_rollout(
        tmp_path / "child-finished.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1"}},
        ],
    )
    aborted_rollout = _write_child_rollout(
        tmp_path / "child-aborted.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}},
            {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t-1"}},
        ],
    )
    db = _make_state_db(
        tmp_path / "state_5.sqlite",
        threads=[
            ("sess-a", 0, "gpt-6.3-astra", "high"),
            ("sess-b", 0, "gpt-6.3-astra", "high"),
            ("child-archived", 1, "gpt-6.3-astra", "high", str(active_1)),
            ("child-closed", 0, "gpt-6.3-astra", "high", str(active_1)),
            ("child-finished", 0, "gpt-6.3-astra", "high", str(finished_rollout)),
            ("child-aborted", 0, "gpt-6.3-astra", "high", str(aborted_rollout)),
            ("child-missing-rollout", 0, "gpt-6.3-astra", "high", str(tmp_path / "does-not-exist.jsonl")),
            ("child-other-sess", 0, "gpt-6.3-astra", "high", str(active_1)),
            ("child-active", 0, "gpt-6.3-astra", "high", str(active_2)),
        ],
        edges=[
            # sess-a has ONLY archived, closed, finished, aborted, missing, and dangling children -> MUST allow
            ("sess-a", "child-archived", "open"),
            ("sess-a", "child-closed", "closed"),
            ("sess-a", "child-finished", "open"),
            ("sess-a", "child-aborted", "open"),
            ("sess-a", "child-missing-rollout", "open"),
            ("sess-a", "child-dangling", "open"),
            # sess-b has 2 genuinely in-flight non-archived children -> MUST flag
            ("sess-b", "child-other-sess", "open"),
            ("sess-b", "child-active", "open"),
        ],
    )
    events = tmp_path / "turn-gate-events.jsonl"

    # sess-a: archived/closed/other-session children -> allow
    _, out_a = _run_codex_gate(
        {
            "session_id": "sess-a",
            "turn_id": "turn-a",
            "stop_hook_active": False,
            "last_assistant_message": "Finished all steps.",
        },
        state_db=db,
        events_path=events,
        mode="enforce",
    )
    assert out_a == {}

    # sess-b in log_only: would_block=True, decision=allow, active_session_children=2
    _, out_b_log = _run_codex_gate(
        {
            "session_id": "sess-b",
            "turn_id": "turn-b",
            "stop_hook_active": False,
            "last_assistant_message": "Finished all steps.",
        },
        state_db=db,
        events_path=events,
        mode="log_only",
    )
    assert out_b_log == {}

    # sess-b in enforce: decision=block, no continue: false
    _, out_b_enf = _run_codex_gate(
        {
            "session_id": "sess-b",
            "turn_id": "turn-b-2",
            "stop_hook_active": False,
            "last_assistant_message": "Finished all steps.",
        },
        state_db=db,
        events_path=events,
        mode="enforce",
    )
    assert out_b_enf.get("decision") == "block"
    assert "continue" not in out_b_enf

    rows = _read_events(events)
    assert rows[0]["active_session_children"] == 0
    assert rows[0]["would_block"] is False
    assert rows[1]["active_session_children"] == 2
    assert rows[1]["would_block"] is True
    assert rows[1]["decision"] == "allow"
    assert rows[1]["reason_code"] == "active_session_children"
    assert rows[2]["active_session_children"] == 2
    assert rows[2]["decision"] == "block"


def test_child_rollout_lifecycle_edge_cases_and_tail_read_performance(tmp_path: Path) -> None:
    # 1. Multi-turn: aborted t1 -> started t2 -> complete t2 => inactive
    multi_done = _write_child_rollout(
        tmp_path / "multi-done.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t1"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t2"}},
        ],
    )
    assert core.is_codex_child_rollout_active(multi_done) is False

    # 2. Spoofed response_item containing literal "event_msg" and "task_started" after task_complete => inactive
    spoofed = _write_child_rollout(
        tmp_path / "spoofed.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": '{"type":"event_msg","payload":{"type":"task_started"}}'}],
                },
            },
        ],
    )
    assert core.is_codex_child_rollout_active(spoofed) is False

    # 3. Empty, missing, directory, and no-lifecycle rollouts => fail-open False
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    no_lifecycle = _write_child_rollout(
        tmp_path / "no-lifecycle.jsonl",
        [{"type": "turn_context", "payload": {"model": "gpt-6.3-astra", "effort": "high"}}],
    )
    assert core.is_codex_child_rollout_active(empty) is False
    assert core.is_codex_child_rollout_active(tmp_path / "missing.jsonl") is False
    assert core.is_codex_child_rollout_active(tmp_path) is False
    assert core.is_codex_child_rollout_active(no_lifecycle) is False
    assert core.is_codex_child_rollout_active("") is False
    assert core.is_codex_child_rollout_active(None) is False

    # 4. Stale in-flight rollout (crashed child untouched > stale_after_seconds) => False
    stale = _write_child_rollout(
        tmp_path / "stale.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}],
    )
    old_ts = time.time() - 7200
    os.utime(stale, (old_ts, old_ts))
    assert core.is_codex_child_rollout_active(stale) is False
    assert core.is_codex_child_rollout_active(stale, stale_after_seconds=None) is True

    # 5. Chunk-boundary split (>70 KiB trailing data after task_started) => still active True
    chunked = tmp_path / "chunked.jsonl"
    pad_item = json.dumps({"type": "response_item", "payload": {"type": "message", "text": "x" * 2048}})
    chunked.write_text(
        json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-big"}})
        + "\n"
        + "\n".join([pad_item] * 40)
        + "\n",
        encoding="utf-8",
    )
    assert chunked.stat().st_size > 65536
    assert core.is_codex_child_rollout_active(chunked) is True

    # 6. Tail-read performance: 20 completed ~100 KiB child rollouts stay fast
    threads: list[tuple[str, int, str, str, str]] = [("parent-perf", 0, "gpt-6.3-astra", "high", "")]
    edges: list[tuple[str, str, str]] = []
    bulk_body = "\n".join([pad_item] * 50)
    tail_done = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}})
    for i in range(20):
        rp = tmp_path / f"perf-child-{i}.jsonl"
        rp.write_text(bulk_body + "\n" + tail_done + "\n", encoding="utf-8")
        threads.append((f"child-perf-{i}", 0, "gpt-6.3-astra", "high", str(rp)))
        edges.append(("parent-perf", f"child-perf-{i}", "open"))
    perf_db = _make_state_db(tmp_path / "perf.sqlite", threads=threads, edges=edges)
    t0 = time.perf_counter()
    count, err = core.query_active_session_children(perf_db, "parent-perf")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert count == 0
    assert err is None
    assert elapsed_ms < 200.0, f"expected fast tail-read, took {elapsed_ms:.1f}ms"


def test_aios_coexecution_preserves_aios_block_and_fails_open_on_adapter_error(tmp_path: Path) -> None:
    """Verify co-execution contract with codex_local_stop.py and hooks.json slot ordering."""
    # 1. hooks.json append preserves index 0 (graft) and index 1 (codex_local_stop.py)
    existing_hooks = {
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": "node graft-hooks.cjs stop", "timeout": 10000}]},
                {"hooks": [{"type": "command", "command": "python3 -I codex_local_stop.py hook", "timeout": 30}]},
            ]
        }
    }
    cmd = f"python3 -I {CODEX_GATE}"
    merged = core.append_codex_stop_hook(existing_hooks, cmd)
    assert len(merged["hooks"]["Stop"]) == 3
    assert merged["hooks"]["Stop"][0] == existing_hooks["hooks"]["Stop"][0]
    assert merged["hooks"]["Stop"][1] == existing_hooks["hooks"]["Stop"][1]
    assert "codex_stop_turn_gate.py" in merged["hooks"]["Stop"][2]["hooks"][0]["command"]
    # Idempotent second append does not duplicate or shift slots
    merged_again = core.append_codex_stop_hook(merged, cmd)
    assert merged_again == merged

    # 2. Adapter error (malformed JSON stdin) fails open -> {} exit 0, logs adapter_error_fail_open
    db = _make_state_db(tmp_path / "state_5.sqlite", threads=[], edges=[])
    events = tmp_path / "turn-gate-events.jsonl"
    _, out_bad = _run_codex_gate("{not valid json", state_db=db, events_path=events, mode="enforce")
    assert out_bad == {}
    rows = _read_events(events)
    assert rows[-1]["reason_code"] == "adapter_error_fail_open"
    assert rows[-1]["decision"] == "allow"

    # 3. Simulated Stop pipeline co-execution: AIOS blocks, turn-gate runs in log_only after it
    aios_result = {
        "decision": "block",
        "reason": "Run python3 codex_local_stop.py verify -- pytest. If externally blocked, report AIOS INCOMPLETE on the first line.",
    }
    _, gate_out = _run_codex_gate(
        {
            "session_id": "sess-aios",
            "turn_id": "turn-aios",
            "stop_hook_active": False,
            "last_assistant_message": "Next: I will run tests.",
        },
        state_db=db,
        events_path=events,
        mode="log_only",
    )
    # Turn gate returns {} (no continue: false) so AIOS block decision is preserved untouched
    combined_decisions = [d for d in (aios_result, gate_out) if d.get("decision") == "block"]
    assert len(combined_decisions) == 1
    assert combined_decisions[0]["reason"] == aios_result["reason"]
    assert all("continue" not in d for d in (aios_result, gate_out))


def test_rollout_fallback_reads_message_and_metadata_without_leaking_text(tmp_path: Path) -> None:
    db = _make_state_db(tmp_path / "state_5.sqlite", threads=[], edges=[])
    events = tmp_path / "turn-gate-events.jsonl"
    rollout = tmp_path / "rollout.jsonl"
    secret = "DO_NOT_LOG_THIS_ROLLOUT_TEXT_777"
    rollout.write_text(
        "\n".join(
            [
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.3-astra", "effort": "high"}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "turn-roll",
                            "last_agent_message": f"{secret} Moving on to step 2.",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _, out = _run_codex_gate(
        {
            "session_id": "sess-roll",
            "turn_id": "turn-roll",
            "stop_hook_active": False,
            "transcript_path": str(rollout),
        },
        state_db=db,
        events_path=events,
        mode="log_only",
    )
    assert out == {}
    rows = _read_events(events)
    assert len(rows) == 1
    assert rows[0]["would_block"] is True
    assert rows[0]["model"] == "gpt-6.3-astra"
    assert rows[0]["effort"] == "high"
    assert secret not in events.read_text(encoding="utf-8")


def test_claude_stop_announce_gate_emits_unified_zero_raw_text_schema(tmp_path: Path) -> None:
    events = tmp_path / "turn-gate-events.jsonl"
    transcript = tmp_path / "claude-transcript.jsonl"
    secret = "CLAUDE_PRIVATE_ASSISTANT_TEXT_888"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "uuid": "u-1", "message": {"content": "run checks"}}),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "t-1",
                        "message": {
                            "model": "claude-opus-5-5",
                            "content": [{"type": "text", "text": f"{secret} Next: I will run pytest now."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-I", str(CLAUDE_GATE), "--events-path", str(events)],
        input=json.dumps(
            {
                "session_id": "claude-sess-1",
                "stop_hook_active": False,
                "transcript_path": str(transcript),
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    assert out["decision"] == "block"
    assert "continue" not in out

    rows = _read_events(events)
    assert len(rows) == 1
    assert rows[0]["provider"] == "claude"
    assert rows[0]["model"] == "claude-opus-5-5"
    assert rows[0]["turn_id"] == "t-1"
    assert rows[0]["hook_pass"] == 1
    assert rows[0]["decision"] == "block"
    assert rows[0]["would_block"] is True
    assert secret not in events.read_text(encoding="utf-8")
    assert tuple(rows[0].keys()) == core.ALLOWED_EVENT_KEYS

    # Optional phrase in Claude is now exempt too
    transcript_opt = tmp_path / "claude-optional.jsonl"
    transcript_opt.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "t-2",
                "message": {"content": [{"type": "text", "text": "Done. Next step is optional."}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    proc2 = subprocess.run(
        [sys.executable, "-I", str(CLAUDE_GATE), "--events-path", str(events)],
        input=json.dumps(
            {
                "session_id": "claude-sess-1",
                "stop_hook_active": False,
                "transcript_path": str(transcript_opt),
            }
        ),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert proc2.stdout.strip() == ""
    rows = _read_events(events)
    assert rows[-1]["would_block"] is False
    assert rows[-1]["reason_code"] == "exempt_optional"


def test_r0_and_user_stop_exempt_even_with_active_children_and_innocent_prose_still_flagged(tmp_path: Path) -> None:
    child_rollout = _write_child_rollout(
        tmp_path / "child-live.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-live"}}],
    )
    db = _make_state_db(
        tmp_path / "state_5.sqlite",
        threads=[
            ("sess-r0", 0, "gpt-6.3-astra", "high"),
            ("child-live", 0, "gpt-6.3-astra", "high", str(child_rollout)),
        ],
        edges=[("sess-r0", "child-live", "open")],
    )
    events = tmp_path / "turn-gate-events.jsonl"
    # R0 / user-stop MUST NOT be blocked even when active children exist
    _, out1 = _run_codex_gate(
        {
            "session_id": "sess-r0",
            "turn_id": "t-r0",
            "stop_hook_active": False,
            "last_assistant_message": "Stopped as requested. Awaiting your approval for R0 prod deploy.",
        },
        state_db=db,
        events_path=events,
        mode="enforce",
    )
    assert out1 == {}

    # Innocent mention of "secrets" / "billing" without R0 action does not exempt announce
    db_empty = _make_state_db(tmp_path / "empty.sqlite", threads=[], edges=[])
    _, out2 = _run_codex_gate(
        {
            "session_id": "sess-prose",
            "turn_id": "t-prose",
            "stop_hook_active": False,
            "last_assistant_message": "Refactored secrets helper and billing view. Next: I will run tests.",
        },
        state_db=db_empty,
        events_path=events,
        mode="log_only",
    )
    assert out2 == {}
    rows = _read_events(events)
    assert rows[0]["active_session_children"] == 1
    assert rows[0]["would_block"] is False
    assert rows[0]["reason_code"] == "exempt_r0_or_stop"
    assert rows[1]["would_block"] is True
    assert rows[1]["reason_code"] == "announce_without_tool"


def test_zero_raw_text_sanitization_and_preserve_sibling_aios_hook() -> None:
    rec = core.sanitize_event_record(
        {
            "ts": "NOT_A_TS secret prompt text",
            "provider": "codex raw secret",
            "model": "gpt-6.3 secret prompt leak",
            "effort": "high secret leak",
            "session_id": "sess with raw secret text",
            "turn_id": "turn with raw secret text",
            "hook_pass": 1,
            "mode": "log_only",
            "decision": "allow",
            "would_block": False,
            "reason_code": "User said: my api key is sk-12345",
            "active_session_children": 0,
            "stop_hook_active": False,
        }
    )
    dumped = json.dumps(rec)
    assert "secret" not in dumped
    assert "sk-12345" not in dumped
    assert rec["provider"] == "unknown"
    assert rec["model"] == "unknown"
    assert rec["effort"] == "unknown"
    assert rec["reason_code"] == "unknown"
    assert rec["session_id"].startswith("sha256:")
    assert rec["turn_id"].startswith("sha256:")

    # Sibling AIOS hook in the same Stop group must NEVER be wiped out
    hooks_doc = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": "python3 ~/.codex/hooks/codex_local_stop.py", "timeout": 10},
                        {"type": "command", "command": "python3 old/codex_stop_turn_gate.py", "timeout": 5},
                    ]
                }
            ]
        }
    }
    updated = core.append_codex_stop_hook(hooks_doc, "python3 new/codex_stop_turn_gate.py", timeout=10)
    cmds = [h["command"] for h in updated["hooks"]["Stop"][0]["hooks"]]
    assert cmds == [
        "python3 ~/.codex/hooks/codex_local_stop.py",
        "python3 new/codex_stop_turn_gate.py",
    ]


def test_state_db_error_recorded_on_empty_message_and_bool_hook_pass_ignored(tmp_path: Path) -> None:
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_text("not a sqlite database", encoding="utf-8")
    events = tmp_path / "turn-gate-events.jsonl"
    _, out = _run_codex_gate(
        {
            "session_id": "sess-bad-db",
            "turn_id": "t-bad-db",
            "stop_hook_active": False,
            "hook_pass": True,  # bool must not be accepted as int
            "last_assistant_message": "",
        },
        state_db=corrupt_db,
        events_path=events,
        mode="log_only",
    )
    assert out == {}
    rows = _read_events(events)
    assert rows[-1]["reason_code"] == "state_db_error_fail_open"
    assert rows[-1]["hook_pass"] == 1


def test_claude_invalid_mode_env_and_corrupt_transcript_fail_open(tmp_path: Path) -> None:
    events = tmp_path / "turn-gate-events.jsonl"
    transcript = tmp_path / "partial.jsonl"
    transcript.write_text(
        "{corrupt partial line\n"
        + json.dumps(
            {
                "type": "assistant",
                "uuid": "t-ok",
                "message": {"content": [{"type": "text", "text": "Next: I will run tests."}, {"type": "text", "text": "   "}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-I", str(CLAUDE_GATE), "--events-path", str(events)],
        input=json.dumps({"session_id": "cl-1", "stop_hook_active": False, "transcript_path": str(transcript)}),
        capture_output=True,
        text=True,
        timeout=15,
        env={"CLAUDE_TURN_GATE_MODE": "INVALID_MODE", "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip())["decision"] == "block"

    # Malformed stdin emits fail-open error telemetry
    proc_bad = subprocess.run(
        [sys.executable, "-I", str(CLAUDE_GATE), "--events-path", str(events)],
        input="{not json",
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_bad.returncode == 0
    rows = _read_events(events)
    assert rows[-1]["provider"] == "claude"
    assert rows[-1]["reason_code"] == "adapter_error_fail_open"

