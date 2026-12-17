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

    # 6. Tail-read performance: 20 completed ~100 KiB child rollouts stay strictly < 50 ms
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
    assert elapsed_ms < 50.0, f"expected <50ms tail-read on completed children, took {elapsed_ms:.1f}ms"


def test_child_rollout_long_line_and_bulk_active_stay_under_50ms(tmp_path: Path) -> None:
    # 1. Single 6 MiB response_item line after task_started -> active in < 50 ms (linear assembly)
    start_line = json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-6m"}})
    big_line = json.dumps({"type": "response_item", "payload": {"text": "a" * (6 * 1024 * 1024)}})
    big_path = tmp_path / "active-6m-line.jsonl"
    big_path.write_text(start_line + "\n" + big_line + "\n", encoding="utf-8")
    db_big = _make_state_db(
        tmp_path / "big.sqlite",
        threads=[
            ("p-big", 0, "gpt-6.3-astra", "high"),
            ("c-big", 0, "gpt-6.3-astra", "high", str(big_path)),
        ],
        edges=[("p-big", "c-big", "open")],
    )
    t0 = time.perf_counter()
    cnt, err = core.query_active_session_children(db_big, "p-big")
    ms_big = (time.perf_counter() - t0) * 1000.0
    assert cnt == 1
    assert err is None
    assert ms_big < 50.0, f"6 MiB single-line active scan took {ms_big:.1f}ms (budget <50ms)"

    # 2. 20 disjoint active rollouts of 4 MiB each -> bounded total work (< 50 ms) with active > 0
    pad_2k = json.dumps({"type": "response_item", "payload": {"text": "x" * 1990}})
    body_4m = start_line + "\n" + "\n".join([pad_2k] * 2048) + "\n"
    threads: list[tuple[str, int, str, str, str]] = [("p-bulk", 0, "gpt-6.3-astra", "high", "")]
    edges: list[tuple[str, str, str]] = []
    for i in range(20):
        rp = tmp_path / f"active-4m-{i}.jsonl"
        rp.write_text(body_4m, encoding="utf-8")
        threads.append((f"c-bulk-{i}", 0, "gpt-6.3-astra", "high", str(rp)))
        edges.append(("p-bulk", f"c-bulk-{i}", "open"))
    db_bulk = _make_state_db(tmp_path / "bulk.sqlite", threads=threads, edges=edges)
    t1 = time.perf_counter()
    cnt_bulk, err_bulk = core.query_active_session_children(db_bulk, "p-bulk")
    ms_bulk = (time.perf_counter() - t1) * 1000.0
    assert cnt_bulk >= 1
    assert ms_bulk < 50.0, f"20x4 MiB active scan took {ms_bulk:.1f}ms (budget <50ms)"
    if cnt_bulk < 20:
        assert err_bulk == "child_rollout_scan_incomplete"


def test_child_rollout_scan_cap_boundary_escaped_terminal_and_clipped_prefix(tmp_path: Path) -> None:
    # 1. Exact cap vs cap + 1 with task_started at byte 0
    cap = 16384
    start_bytes = (
        json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-cap"}}) + "\n"
    ).encode("utf-8")
    pad_prefix = b'{"type":"response_item","payload":{"text":"'
    pad_suffix = b'"}}\n'

    exact_fill_len = cap - len(start_bytes) - len(pad_prefix) - len(pad_suffix)
    assert exact_fill_len > 0
    at_cap = tmp_path / "at-cap.jsonl"
    at_cap.write_bytes(start_bytes + pad_prefix + (b"z" * exact_fill_len) + pad_suffix)
    assert at_cap.stat().st_size == cap
    assert core.inspect_codex_child_rollout(at_cap, max_scan_bytes=cap) == "active"

    over_cap = tmp_path / "over-cap.jsonl"
    over_cap.write_bytes(start_bytes + pad_prefix + (b"z" * (exact_fill_len + 1)) + pad_suffix)
    assert over_cap.stat().st_size == cap + 1
    assert core.inspect_codex_child_rollout(over_cap, max_scan_bytes=cap) == "unknown"

    # Over cap WITH task_complete at tail -> still verified inactive immediately
    over_cap_done = tmp_path / "over-cap-done.jsonl"
    done_bytes = (
        json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-cap"}}) + "\n"
    ).encode("utf-8")
    over_cap_done.write_bytes(start_bytes + pad_prefix + (b"z" * (exact_fill_len + 1)) + pad_suffix + done_bytes)
    assert over_cap_done.stat().st_size > cap
    assert core.inspect_codex_child_rollout(over_cap_done, max_scan_bytes=cap) == "inactive"

    # Hook surfaces explicit child_rollout_scan_incomplete_fail_open instead of silent clean
    db_cap = _make_state_db(
        tmp_path / "cap.sqlite",
        threads=[("p-cap", 0, "gpt-6.3-astra", "high"), ("c-cap", 0, "gpt-6.3-astra", "high", str(over_cap))],
        edges=[("p-cap", "c-cap", "open")],
    )
    cnt_cap, err_cap = core.query_active_session_children(db_cap, "p-cap", max_scan_bytes=cap)
    assert cnt_cap == 0
    assert err_cap == "child_rollout_scan_incomplete"

    # 2. Clipped prefix at exact scan boundary: junk{"type":"event_msg","payload":{"type":"task_started"}}
    malformed_line = b'junk{"type":"event_msg","payload":{"type":"task_started","turn_id":"t-bad"}}\n'
    clipped = tmp_path / "clipped.jsonl"
    clipped.write_bytes(malformed_line)
    # Full scan (pos==0) sees leading "junk" -> inactive
    assert core.inspect_codex_child_rollout(clipped, max_scan_bytes=len(malformed_line)) == "inactive"
    # Scan cap landing right between "junk" and "{" -> MUST NOT parse clipped suffix as active
    suffix_len = len(malformed_line) - 4
    assert core.inspect_codex_child_rollout(clipped, max_scan_bytes=suffix_len) == "unknown"

    # 3. JSON Unicode-escaped terminal event (task_complet\u0065) closes active start
    escaped_done = tmp_path / "escaped-done.jsonl"
    escaped_done.write_text(
        '{"type":"event_msg","payload":{"type":"task_started","turn_id":"t1"}}\n'
        '{"type":"event_msg","payload":{"type":"task_complet\\u0065","turn_id":"t1"}}\n',
        encoding="utf-8",
    )
    assert core.inspect_codex_child_rollout(escaped_done) == "inactive"

    # 4. Strict UTF-8 rejects invalid byte sequences in lifecycle line
    bad_utf8 = tmp_path / "bad-utf8.jsonl"
    bad_utf8.write_bytes(b'{"type":"event_msg","payload":{"type":"task_started","note":"\xff\xfe"}}\n')
    assert core.inspect_codex_child_rollout(bad_utf8) == "inactive"


def test_malformed_child_rows_isolated_from_healthy_siblings_in_cli(tmp_path: Path) -> None:
    healthy = _write_child_rollout(
        tmp_path / "healthy.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-ok"}}],
    )
    bad_list_type = _write_child_rollout(
        tmp_path / "bad-list.jsonl",
        [{"type": "event_msg", "payload": {"type": ["task_started"]}}],
    )
    bad_dict_type = _write_child_rollout(
        tmp_path / "bad-dict.jsonl",
        [{"type": "event_msg", "payload": {"type": {"task_complete": True}}}],
    )
    db_path = tmp_path / "malformed.sqlite"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                archived INTEGER NOT NULL DEFAULT 0,
                model TEXT,
                reasoning_effort TEXT,
                rollout_path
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
            [
                ("p-iso", 0, "gpt-6.3-astra", "high", ""),
                ("c-list", 0, "gpt-6.3-astra", "high", str(bad_list_type)),
                ("c-dict", 0, "gpt-6.3-astra", "high", str(bad_dict_type)),
                ("c-nul", 0, "gpt-6.3-astra", "high", "/tmp/bad\x00path.jsonl"),
                ("c-blob", 0, "gpt-6.3-astra", "high", b"/tmp/blob-path.jsonl"),
                ("c-badhome", 0, "gpt-6.3-astra", "high", "~nonexistent_codex_user_xyz_999/r.jsonl"),
                ("c-healthy", 0, "gpt-6.3-astra", "high", str(healthy)),
            ],
        )
        conn.executemany(
            "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?, ?, ?)",
            [
                ("p-iso", "c-list", "open"),
                ("p-iso", "c-dict", "open"),
                ("p-iso", "c-nul", "open"),
                ("p-iso", "c-blob", "open"),
                ("p-iso", "c-badhome", "open"),
                ("p-iso", "c-healthy", "open"),
            ],
        )
        conn.commit()

    events = tmp_path / "events.jsonl"
    _, out = _run_codex_gate(
        {
            "session_id": "p-iso",
            "turn_id": "t-iso",
            "stop_hook_active": False,
            "last_assistant_message": "Finished all checks.",
        },
        state_db=db_path,
        events_path=events,
        mode="log_only",
    )
    assert out == {}
    rows = _read_events(events)
    assert len(rows) == 1
    assert rows[0]["active_session_children"] == 1
    assert rows[0]["would_block"] is True
    assert rows[0]["reason_code"] == "active_session_children"

    # Rollup CLI also exits 0 and preserves the healthy sibling count (1)
    rollup_bin = REPO_ROOT / "bin" / "turn-gate-rollup"
    proc = subprocess.run(
        [
            str(rollup_bin),
            "--events",
            str(events),
            "--codex-state-db",
            str(db_path),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["providers"]["codex"]["active_session_children_total"] == 1


def test_dense_token_count_and_oversized_json_stay_under_50ms_and_isolate_invalid_sqlite_text(
    tmp_path: Path,
) -> None:
    # 1. Dense 50,000 compact event_msg/token_count lines + healthy sibling -> < 50 ms
    start_line = json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-dense"}})
    tok_line = '{"type":"event_msg","payload":{"type":"token_count"}}'
    dense_path = tmp_path / "dense-token-count.jsonl"
    dense_path.write_text(start_line + "\n" + "\n".join([tok_line] * 50000) + "\n", encoding="utf-8")
    healthy_path = _write_child_rollout(
        tmp_path / "healthy-sib.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-ok"}}],
    )
    db_dense = _make_state_db(
        tmp_path / "dense.sqlite",
        threads=[
            ("p-dense", 0, "gpt-6.3-astra", "high"),
            ("c-dense", 0, "gpt-6.3-astra", "high", str(dense_path)),
            ("c-sib", 0, "gpt-6.3-astra", "high", str(healthy_path)),
        ],
        edges=[("p-dense", "c-dense", "open"), ("p-dense", "c-sib", "open")],
    )
    t0 = time.perf_counter()
    cnt_dense, err_dense = core.query_active_session_children(db_dense, "p-dense")
    ms_dense = (time.perf_counter() - t0) * 1000.0
    assert cnt_dense == 2
    assert err_dense is None
    assert ms_dense < 50.0, f"dense token_count scan took {ms_dense:.1f}ms (budget <50ms)"

    # 2. Single 4.2 MiB synthetic JSONL with 2.1M ints + escape token stays < 50 ms
    huge_ints = tmp_path / "huge-ints.jsonl"
    huge_ints.write_text(
        start_line + '\n{"type":"event_msg","payload":{"type":"task_complet\\u0065","nums":['
        + ",".join(["1"] * 1_200_000)
        + "]}}\n",
        encoding="utf-8",
    )
    db_ints = _make_state_db(
        tmp_path / "ints.sqlite",
        threads=[
            ("p-ints", 0, "gpt-6.3-astra", "high"),
            ("c-ints", 0, "gpt-6.3-astra", "high", str(huge_ints)),
        ],
        edges=[("p-ints", "c-ints", "open")],
    )
    t1 = time.perf_counter()
    cnt_ints, err_ints = core.query_active_session_children(db_ints, "p-ints")
    ms_ints = (time.perf_counter() - t1) * 1000.0
    assert cnt_ints == 0
    assert err_ints == "child_rollout_scan_incomplete"
    assert ms_ints < 50.0, f"oversized JSON decode took {ms_ints:.1f}ms (budget <50ms)"

    # 3. Invalid SQLite TEXT (CAST(X'FF' AS TEXT)) + child Stop event with ~invaliduser -> CLIs exit 0 & keep sibling
    db_bad = tmp_path / "bad-text.sqlite"
    with contextlib.closing(sqlite3.connect(db_bad)) as conn:
        conn.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                archived INTEGER NOT NULL DEFAULT 0,
                model TEXT,
                reasoning_effort TEXT,
                rollout_path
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
        conn.execute("INSERT INTO threads VALUES ('p-bad', 0, 'gpt-6.3-astra', 'high', '')")
        conn.execute("INSERT INTO threads VALUES ('c-ff', 0, 'gpt-6.3-astra', 'high', CAST(X'FF' AS TEXT))")
        conn.execute(
            "INSERT INTO threads VALUES ('c-badhome', 0, 'gpt-6.3-astra', 'high', '~invaliduser_716312000/x')"
        )
        conn.execute(
            "INSERT INTO threads VALUES ('c-ok', 0, 'gpt-6.3-astra', 'high', ?)",
            (str(healthy_path),),
        )
        conn.executemany(
            "INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')",
            [("p-bad", "c-ff"), ("p-bad", "c-badhome"), ("p-bad", "c-ok")],
        )
        conn.commit()

    events = tmp_path / "bad-text-events.jsonl"
    # Parent Stop event + bad-home child's own Stop event
    _run_codex_gate(
        {"session_id": "p-bad", "turn_id": "t-p", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_bad,
        events_path=events,
        mode="log_only",
    )
    _run_codex_gate(
        {"session_id": "c-badhome", "turn_id": "t-c", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_bad,
        events_path=events,
        mode="log_only",
    )
    rows = _read_events(events)
    assert rows[0]["active_session_children"] == 1
    assert rows[0]["reason_code"] == "active_session_children"
    assert rows[0]["child_rollout_scan_incomplete"] is False

    rollup_bin = REPO_ROOT / "bin" / "turn-gate-rollup"
    proc = subprocess.run(
        [str(rollup_bin), "--events", str(events), "--codex-state-db", str(db_bad), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["providers"]["codex"]["active_session_children_total"] == 1
    assert payload["providers"]["codex"]["compaction_source_proven"] is False

    # 4. Mixed partial count (1 healthy active + 1 over-8MiB child) preserves primary reason + incomplete flag
    over_8m = tmp_path / "over-8m-mixed.jsonl"
    pad_2k = json.dumps({"type": "response_item", "payload": {"text": "z" * 1990}})
    over_8m.write_text(start_line + "\n" + "\n".join([pad_2k] * 4200) + "\n", encoding="utf-8")
    db_mixed = _make_state_db(
        tmp_path / "mixed.sqlite",
        threads=[
            ("p-mix", 0, "gpt-6.3-astra", "high"),
            ("c-ok", 0, "gpt-6.3-astra", "high", str(healthy_path)),
            ("c-over", 0, "gpt-6.3-astra", "high", str(over_8m)),
        ],
        edges=[("p-mix", "c-ok", "open"), ("p-mix", "c-over", "open")],
    )
    events_mix = tmp_path / "mixed-events.jsonl"
    _run_codex_gate(
        {"session_id": "p-mix", "turn_id": "t-mix", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_mixed,
        events_path=events_mix,
        mode="log_only",
    )
    mix_rows = _read_events(events_mix)
    assert len(mix_rows) == 1
    assert mix_rows[0]["active_session_children"] == 1
    assert mix_rows[0]["would_block"] is True
    assert mix_rows[0]["reason_code"] == "active_session_children"
    assert mix_rows[0]["child_rollout_scan_incomplete"] is True

    proc_mix = subprocess.run(
        [str(rollup_bin), "--events", str(events_mix), "--codex-state-db", str(db_mixed), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_mix.returncode == 0, proc_mix.stderr
    mix_payload = json.loads(proc_mix.stdout)
    assert mix_payload["providers"]["codex"]["active_session_children_total"] == "N/A"
    assert mix_payload["providers"]["codex"]["aios_or_trust_error_count"] == 1


def test_rollup_overlong_path_outsize_int_corrupt_utf8_and_utf16_sqlite(tmp_path: Path) -> None:
    rollup_bin = REPO_ROOT / "bin" / "turn-gate-rollup"

    # 1. Overlong 256-byte path component with child Stop -> exit 0, compaction unproven
    overlong_path = str(tmp_path / ("a" * 256))
    db_long = _make_state_db(
        tmp_path / "overlong.sqlite",
        threads=[("c-long", 0, "gpt-6.3-astra", "high", overlong_path)],
        edges=[],
    )
    events_long = tmp_path / "long-events.jsonl"
    _run_codex_gate(
        {"session_id": "c-long", "turn_id": "t-long", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_long,
        events_path=events_long,
        mode="log_only",
    )
    proc_long = subprocess.run(
        [str(rollup_bin), "--events", str(events_long), "--codex-state-db", str(db_long), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_long.returncode == 0, proc_long.stderr
    assert json.loads(proc_long.stdout)["providers"]["codex"]["compaction_source_proven"] is False

    # 2. 5000-digit integer in task_complete closes active start AND does not crash rollup CLI
    outsize_rollout = tmp_path / "outsize-int.jsonl"
    outsize_rollout.write_text(
        '{"type":"event_msg","payload":{"type":"task_started","turn_id":"t-big-int"}}\n'
        + '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"t-big-int","n":'
        + ("9" * 5000)
        + "}}\n",
        encoding="utf-8",
    )
    assert core.inspect_codex_child_rollout(outsize_rollout) == "inactive"
    db_int = _make_state_db(
        tmp_path / "outsize-int.sqlite",
        threads=[("c-int", 0, "gpt-6.3-astra", "high", str(outsize_rollout))],
        edges=[],
    )
    events_int = tmp_path / "int-events.jsonl"
    _run_codex_gate(
        {"session_id": "c-int", "turn_id": "t-big-int", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_int,
        events_path=events_int,
        mode="log_only",
    )
    proc_int = subprocess.run(
        [str(rollup_bin), "--events", str(events_int), "--codex-state-db", str(db_int), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_int.returncode == 0, proc_int.stderr
    assert json.loads(proc_int.stdout)["providers"]["codex"]["compaction_source_proven"] is True

    # 3. Corrupt UTF-8 (0xff) in sole task_complete record is NOT accepted as compaction proof
    bad_utf8_comp = tmp_path / "corrupt-compaction.jsonl"
    bad_utf8_comp.write_bytes(
        b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"qa-1","note":"\xff"}}\n'
    )
    db_utf8 = _make_state_db(
        tmp_path / "utf8-comp.sqlite",
        threads=[("c-utf8", 0, "gpt-6.3-astra", "high", str(bad_utf8_comp))],
        edges=[],
    )
    events_utf8 = tmp_path / "utf8-events.jsonl"
    _run_codex_gate(
        {"session_id": "c-utf8", "turn_id": "qa-1", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db_utf8,
        events_path=events_utf8,
        mode="log_only",
    )
    proc_utf8 = subprocess.run(
        [str(rollup_bin), "--events", str(events_utf8), "--codex-state-db", str(db_utf8), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_utf8.returncode == 0, proc_utf8.stderr
    assert json.loads(proc_utf8.stdout)["providers"]["codex"]["compaction_source_proven"] is False

    # 4. UTF-16LE SQLite DB still counts valid active child in both hook and rollup
    active_rollout = _write_child_rollout(
        tmp_path / "utf16-active.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-16"}}],
    )
    db_utf16 = tmp_path / "utf16.sqlite"
    with contextlib.closing(sqlite3.connect(db_utf16)) as conn:
        conn.execute("PRAGMA encoding = 'UTF-16le'")
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0, model TEXT, reasoning_effort TEXT, rollout_path TEXT)"
        )
        conn.execute(
            "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO threads VALUES ('p-16', 0, 'gpt-6.3-astra', 'high', '')")
        conn.execute(
            "INSERT INTO threads VALUES ('c-16', 0, 'gpt-6.3-astra', 'high', ?)",
            (str(active_rollout),),
        )
        conn.execute("INSERT INTO thread_spawn_edges VALUES ('p-16', 'c-16', 'open')")
        conn.commit()
    cnt_16, err_16 = core.query_active_session_children(db_utf16, "p-16")
    assert cnt_16 == 1
    assert err_16 is None
    proc_16 = subprocess.run(
        [str(rollup_bin), "--events", str(events_utf8), "--codex-state-db", str(db_utf16), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_16.returncode == 0, proc_16.stderr
    assert json.loads(proc_16.stdout)["providers"]["codex"]["active_session_children_total"] == 1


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


def test_mixed_corrupt_compaction_deep_nesting_and_parent_transcript_isolation(tmp_path: Path) -> None:
    rollup_bin = REPO_ROOT / "bin" / "turn-gate-rollup"

    # 1. Mixed compaction evidence: corrupt UTF-8 0xff in contextcompaction marker + valid task_complete
    #    must report unknown compaction coverage (proven=False, excluded="N/A", user_turns="N/A").
    mixed_rollout = tmp_path / "mixed-compaction.jsonl"
    mixed_rollout.write_bytes(
        b'{"type":"event_msg","payload":{"type":"contextcompaction","turn_id":"qa-1","note":"bad\xffbyte"}}\n'
        b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"qa-1"}}\n'
    )
    db_mixed = _make_state_db(
        tmp_path / "mixed.sqlite",
        threads=[("s-mixed", 0, "gpt-6.3-astra", "high", str(mixed_rollout))],
        edges=[],
    )
    ev_mixed = tmp_path / "ev-mixed.jsonl"
    _, out_m = _run_codex_gate(
        {
            "session_id": "s-mixed",
            "turn_id": "qa-1",
            "stop_hook_active": False,
            "last_assistant_message": "Done.",
        },
        state_db=db_mixed,
        events_path=ev_mixed,
        mode="log_only",
    )
    assert out_m == {}
    proc_mixed = subprocess.run(
        [
            str(rollup_bin),
            "--events",
            str(ev_mixed),
            "--codex-state-db",
            str(db_mixed),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_mixed.returncode == 0, proc_mixed.stderr
    codex_mixed = json.loads(proc_mixed.stdout)["providers"]["codex"]
    assert codex_mixed["compaction_source_proven"] is False
    assert codex_mixed["denominators"]["compaction_turns_excluded"] == "N/A"
    assert codex_mixed["denominators"]["non_compaction_user_turns"] == "N/A"

    # 2. Deeply nested JSON (20,000 nested arrays) in child rollout + healthy active sibling
    #    must exit 0 in both CLIs, preserve healthy sibling count (1), and mark compaction proof unknown.
    nested_rollout = tmp_path / "nested-child.jsonl"
    nested_payload = "[" * 20000 + '"task_started"' + "]" * 20000
    nested_rollout.write_text(
        f'{{"type":"event_msg","payload":{{"type":{nested_payload},"turn_id":"t-nest"}}}}\n',
        encoding="utf-8",
    )
    healthy_sib = _write_child_rollout(
        tmp_path / "healthy-sib-nest.jsonl",
        [{"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-ok"}}],
    )
    db_nest = _make_state_db(
        tmp_path / "nested.sqlite",
        threads=[
            ("p-nest", 0, "gpt-6.3-astra", "high", str(tmp_path / "p-nest.jsonl")),
            ("c-nest", 0, "gpt-6.3-astra", "high", str(nested_rollout)),
            ("c-ok", 0, "gpt-6.3-astra", "high", str(healthy_sib)),
        ],
        edges=[("p-nest", "c-nest", "open"), ("p-nest", "c-ok", "open")],
    )
    ev_nest = tmp_path / "ev-nest.jsonl"
    _, out_child = _run_codex_gate(
        {
            "session_id": "c-nest",
            "turn_id": "t-nest",
            "stop_hook_active": False,
            "last_assistant_message": "Child done.",
        },
        state_db=db_nest,
        events_path=ev_nest,
        mode="log_only",
    )
    assert out_child == {}
    _, out_parent = _run_codex_gate(
        {
            "session_id": "p-nest",
            "turn_id": "t-p",
            "stop_hook_active": False,
            "last_assistant_message": "Parent done.",
        },
        state_db=db_nest,
        events_path=ev_nest,
        mode="log_only",
    )
    assert out_parent == {}
    nest_rows = _read_events(ev_nest)
    assert nest_rows[-1]["active_session_children"] == 1
    assert nest_rows[-1]["child_rollout_scan_incomplete"] is True

    proc_nest = subprocess.run(
        [
            str(rollup_bin),
            "--events",
            str(ev_nest),
            "--codex-state-db",
            str(db_nest),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_nest.returncode == 0, proc_nest.stderr
    codex_nest = json.loads(proc_nest.stdout)["providers"]["codex"]
    assert codex_nest["active_session_children_total"] == "N/A"
    assert codex_nest["compaction_source_proven"] is False

    # 3. Exhausted decode on later terminal/restart event MUST NOT fall through to older lifecycle state
    #    (a) task_started -> deep-nested task_complete + healthy sibling -> hook counts 1 (incomplete=True), rollup N/A
    deep_aux = "[" * 20000 + "1" + "]" * 20000
    deep_term_rollout = tmp_path / "deep-term.jsonl"
    deep_term_rollout.write_text(
        '{"type":"event_msg","payload":{"type":"task_started","turn_id":"t-1"}}\n'
        f'{{"type":"event_msg","payload":{{"type":"task_complete","turn_id":"t-1","aux":{deep_aux}}}}}\n',
        encoding="utf-8",
    )
    db_deep_term = _make_state_db(
        tmp_path / "deep-term.sqlite",
        threads=[
            ("p-dt", 0, "gpt-6.3-astra", "high", ""),
            ("c-dt", 0, "gpt-6.3-astra", "high", str(deep_term_rollout)),
            ("c-ok", 0, "gpt-6.3-astra", "high", str(healthy_sib)),
        ],
        edges=[("p-dt", "c-dt", "open"), ("p-dt", "c-ok", "open")],
    )
    ev_dt = tmp_path / "ev-dt.jsonl"
    _, out_dt = _run_codex_gate(
        {
            "session_id": "p-dt",
            "turn_id": "t-p",
            "stop_hook_active": False,
            "last_assistant_message": "Parent done.",
        },
        state_db=db_deep_term,
        events_path=ev_dt,
        mode="log_only",
    )
    assert out_dt == {}
    dt_rows = _read_events(ev_dt)
    assert dt_rows[-1]["active_session_children"] == 1
    assert dt_rows[-1]["child_rollout_scan_incomplete"] is True
    assert dt_rows[-1]["would_block"] is True
    proc_dt = subprocess.run(
        [str(rollup_bin), "--events", str(ev_dt), "--codex-state-db", str(db_deep_term), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_dt.returncode == 0, proc_dt.stderr
    assert json.loads(proc_dt.stdout)["providers"]["codex"]["active_session_children_total"] == "N/A"

    #    (b) Reverse order: task_complete -> deep-nested task_started -> incomplete=True, rollup N/A
    deep_restart_rollout = tmp_path / "deep-restart.jsonl"
    deep_restart_rollout.write_text(
        '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"t-1"}}\n'
        f'{{"type":"event_msg","payload":{{"type":"task_started","turn_id":"t-2","aux":{deep_aux}}}}}\n',
        encoding="utf-8",
    )
    db_deep_restart = _make_state_db(
        tmp_path / "deep-restart.sqlite",
        threads=[
            ("p-dr", 0, "gpt-6.3-astra", "high", ""),
            ("c-dr", 0, "gpt-6.3-astra", "high", str(deep_restart_rollout)),
        ],
        edges=[("p-dr", "c-dr", "open")],
    )
    ev_dr = tmp_path / "ev-dr.jsonl"
    _, out_dr = _run_codex_gate(
        {
            "session_id": "p-dr",
            "turn_id": "t-p",
            "stop_hook_active": False,
            "last_assistant_message": "Parent done.",
        },
        state_db=db_deep_restart,
        events_path=ev_dr,
        mode="log_only",
    )
    assert out_dr == {}
    dr_rows = _read_events(ev_dr)
    assert dr_rows[-1]["active_session_children"] == 0
    assert dr_rows[-1]["child_rollout_scan_incomplete"] is True
    assert dr_rows[-1]["reason_code"] == "child_rollout_scan_incomplete_fail_open"
    proc_dr = subprocess.run(
        [str(rollup_bin), "--events", str(ev_dr), "--codex-state-db", str(db_deep_restart), "--format", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc_dr.returncode == 0, proc_dr.stderr
    assert json.loads(proc_dr.stdout)["providers"]["codex"]["active_session_children_total"] == "N/A"

    # 4. Parent Stop omitting model/effort with transcript_path containing a 5,000-digit integer
    #    must isolate transcript parsing and still enumerate the healthy active child (1).
    big_int_transcript = tmp_path / "parent-bigint.jsonl"
    big_int_transcript.write_text(
        '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"t-big","huge":'
        + ("9" * 5000)
        + ',"last_agent_message":"Finished cleanly."}}\n',
        encoding="utf-8",
    )
    ev_big = tmp_path / "ev-bigint.jsonl"
    _, out_big = _run_codex_gate(
        {
            "session_id": "p-nest",
            "turn_id": "t-big",
            "stop_hook_active": False,
            "transcript_path": str(big_int_transcript),
        },
        state_db=db_nest,
        events_path=ev_big,
        mode="log_only",
    )
    assert out_big == {}
    big_rows = _read_events(ev_big)
    assert len(big_rows) == 1
    assert big_rows[0]["active_session_children"] == 1
    assert big_rows[0]["would_block"] is True
    assert big_rows[0]["reason_code"] == "active_session_children"

    # 5. Numeric turn_id (42) on a later turn with R0 text must NOT override evaluated turn qa-1 or "42"
    numeric_turn_transcript = tmp_path / "parent-numeric-turn.jsonl"
    numeric_turn_transcript.write_text(
        '{"type":"event_msg","payload":{"type":"task_complete","turn_id":"qa-1","last_agent_message":"Finished qa-1."}}\n'
        '{"type":"event_msg","payload":{"type":"task_started","turn_id":42}}\n'
        '{"type":"response_item","payload":{"type":"message","role":"assistant","turn_id":42,"content":"Stopped as requested. Awaiting your approval for R0 prod deploy."}}\n'
        '{"type":"event_msg","payload":{"type":"task_complete","turn_id":42,"last_agent_message":"Stopped as requested. Awaiting your approval for R0 prod deploy."}}\n',
        encoding="utf-8",
    )
    for eval_turn in ("qa-1", "42"):
        ev_num = tmp_path / f"ev-num-{eval_turn}.jsonl"
        _, out_num = _run_codex_gate(
            {
                "session_id": "p-nest",
                "turn_id": eval_turn,
                "stop_hook_active": False,
                "transcript_path": str(numeric_turn_transcript),
            },
            state_db=db_nest,
            events_path=ev_num,
            mode="log_only",
        )
        assert out_num == {}
        num_rows = _read_events(ev_num)
        assert num_rows[-1]["active_session_children"] == 1
        assert num_rows[-1]["would_block"] is True
        assert num_rows[-1]["reason_code"] == "active_session_children"


def test_dense_near_limit_records_across_multiple_children_respect_scan_deadline(tmp_path: Path) -> None:
    """FF-20261216-0c2d65bad3d5: dense near-512KiB integer arrays across multiple children stay <50ms."""
    def _tok(n: int) -> str:
        return json.dumps(
            {"type": "event_msg", "payload": {"type": "token_count", "note": "task_complete", "aux": [0] * n}},
            separators=(",", ":"),
        )

    start = json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}, separators=(",", ":"))
    filler = json.dumps({"type": "response_item", "payload": {"text": "x" * 327671}}, separators=(",", ":"))

    c1 = tmp_path / "child-dense-1.jsonl"
    c2 = tmp_path / "child-dense-2.jsonl"
    c1.write_text("\n".join([start, _tok(257001), _tok(117001)]) + "\n", encoding="utf-8")
    c2.write_text("\n".join([start, _tok(258001), _tok(258001), filler]) + "\n", encoding="utf-8")

    db = _make_state_db(
        tmp_path / "dense_multi.sqlite",
        threads=[
            ("p-dense", 0, "gpt-5.4", "medium", ""),
            ("c1", 0, "gpt-5.4", "medium", str(c1)),
            ("c2", 0, "gpt-5.4", "medium", str(c2)),
        ],
        edges=[("p-dense", "c1", "open"), ("p-dense", "c2", "open")],
    )

    for _ in range(3):
        t0 = time.monotonic()
        active, err = core.query_active_session_children(db, "p-dense")
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"dense near-limit multi-child scan took {elapsed_ms:.1f}ms (budget <50ms)"
        assert err == "child_rollout_scan_incomplete"
        assert 0 <= active <= 1

    # Unbounded scan (budget_seconds=None, used by offline rollup) still classifies both children accurately
    active_unbounded, err_unbounded = core.query_active_session_children(db, "p-dense", budget_seconds=None)
    assert active_unbounded == 2
    assert err_unbounded is None

    # Hook CLI surfaces child_rollout_scan_incomplete=True
    ev = tmp_path / "ev-dense-multi.jsonl"
    _, out = _run_codex_gate(
        {"session_id": "p-dense", "turn_id": "t-dense", "stop_hook_active": False, "last_assistant_message": "Done."},
        state_db=db,
        events_path=ev,
        mode="log_only",
    )
    assert out == {}
    rows = _read_events(ev)
    assert len(rows) == 1
    assert rows[0]["child_rollout_scan_incomplete"] is True

    # Already-exhausted deadline before single-line / tail / first_part decodes returns unknown immediately
    tiny = tmp_path / "tiny-active.jsonl"
    tiny.write_text(start + "\n", encoding="utf-8")
    assert core.inspect_codex_child_rollout(tiny, deadline_monotonic=time.monotonic() - 1.0) == "unknown"


