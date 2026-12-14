#!/usr/bin/env python3
"""Claude Stop announce gate using shared turn_gate.core + zero-raw-text JSONL telemetry.

Preserves existing stop-announce-gate.py behavior while fixing the `"optional"` false
positive and emitting the unified turn-gate-events.jsonl schema (additive, fail-open).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import core  # noqa: E402

LAUNCH_RE = re.compile(r"agentId:\s*([0-9a-f]{8,})")
TASK_ID_RE = re.compile(r"<task-id>([0-9a-f]{8,})</task-id>")
PENDING_TOOLS = {
    "Monitor",
    "ScheduleWakeup",
    "AskUserQuestion",
    "CronCreate",
    "delegate_task",
    "mcp__t3-code__delegate_task",
    "mcp_t3-code_delegate_task",
    "t3_thread_launch",
    "mcp__t3-code__t3_thread_launch",
    "mcp_t3-code_t3_thread_launch",
    "invoke_subagent",
    "ask_question",
}


def _text_of(entry: dict[str, Any]) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    out: list[str] = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict):
            val = block.get("text") or block.get("content") or ""
            out.append(val if isinstance(val, str) else json.dumps(val))
    return "\n".join(out)


def _inspect_claude_transcript(
    transcript_path: Path,
) -> tuple[str | None, bool, int, str | None, str | None]:
    """Return (final_assistant_text, has_pending_bg, pending_children, model, turn_id)."""
    entries: list[dict[str, Any]] = []
    with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)

    launched: set[str] = set()
    finished: set[str] = set()
    model: str | None = None
    turn_id: str | None = None

    for entry in entries:
        msg_obj = entry.get("message")
        if isinstance(msg_obj, dict) and msg_obj.get("model"):
            model = str(msg_obj["model"])
        if entry.get("uuid"):
            turn_id = str(entry["uuid"])
        text = _text_of(entry)
        if entry.get("type") == "user":
            for match in TASK_ID_RE.finditer(text):
                if "<status>" in text and "may resume on its own" not in text:
                    finished.add(match.group(1))
        for match in LAUNCH_RE.finditer(text):
            launched.add(match.group(1))

    turn: list[dict[str, Any]] = []
    for entry in reversed(entries):
        if entry.get("type") not in ("user", "assistant"):
            continue
        content = (entry.get("message") or {}).get("content")
        is_tool_result_only = (
            isinstance(content, list)
            and bool(content)
            and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        )
        if entry["type"] == "user" and not is_tool_result_only:
            break
        turn.append(entry)
    turn.reverse()

    final_text: str | None = None
    pending_bg = False
    for entry in turn:
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            final_text = content
            continue
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                txt = str(block.get("text") or "")
                if txt.strip():
                    final_text = txt
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                if (
                    block.get("name") in PENDING_TOOLS
                    or inp.get("ToolName") in ("delegate_task", "t3_thread_launch")
                    or inp.get("run_in_background")
                    or "--detach" in str(inp.get("command", ""))
                    or "--detach" in str(inp.get("CommandLine", ""))
                ):
                    pending_bg = True

    pending_children = len(launched - finished)
    return final_text, pending_bg or (pending_children > 0), pending_children, model, turn_id


def evaluate_claude_hook_event(
    hook: dict[str, Any],
    *,
    mode: str = "enforce",
    events_path: Path | None = core.DEFAULT_EVENTS_PATH,
) -> tuple[dict[str, Any], dict[str, Any]]:
    stop_hook_active = bool(hook.get("stop_hook_active", False))
    raw_pass = hook.get("hook_pass")
    hook_pass = (
        int(raw_pass)
        if (isinstance(raw_pass, int) and not isinstance(raw_pass, bool) and raw_pass >= 1)
        else (2 if stop_hook_active else 1)
    )
    session_id = str(hook.get("session_id") or "")
    turn_id = str(hook.get("turn_id") or "")
    model = str(hook.get("model") or "") or None
    effort = str(hook.get("effort") or "") or None

    final_text: str | None = None
    pending_bg = False
    pending_children = 0
    transcript_raw = hook.get("transcript_path")
    if not stop_hook_active and transcript_raw:
        final_text, pending_bg, pending_children, t_model, t_turn = _inspect_claude_transcript(
            Path(str(transcript_raw)).expanduser()
        )
        model = model or t_model
        turn_id = turn_id or (t_turn or "")

    # In Claude, background subagents DO wake the parent turn, so pending_bg exempts stopping.
    evaluation = core.evaluate_turn_message(
        final_text,
        stop_hook_active=stop_hook_active,
        active_session_children=0,
        has_pending_background=pending_bg,
    )
    effective_mode = mode if mode in core.VALID_MODES else "enforce"
    decision, stdout_payload = core.apply_mode(
        evaluation,
        mode=effective_mode,
        stop_hook_active=stop_hook_active,
    )
    stdout_payload.pop("continue", None)

    record = core.build_event_record(
        provider="claude",
        model=model,
        effort=effort,
        session_id=session_id,
        turn_id=turn_id,
        hook_pass=hook_pass,
        mode=effective_mode,
        decision=decision,
        would_block=evaluation.would_block,
        reason_code=evaluation.reason_code,
        active_session_children=pending_children,
        stop_hook_active=stop_hook_active,
    )
    if events_path is not None:
        core.append_event_jsonl(events_path, record)
    return stdout_payload, record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="claude-stop-announce-gate",
        description="Claude Stop announce gate with unified zero-raw-text JSONL telemetry.",
    )
    parser.add_argument(
        "--mode",
        choices=core.VALID_MODES,
        default=None,
        help="gate mode (default CLAUDE_TURN_GATE_MODE or enforce)",
    )
    parser.add_argument(
        "--events-path",
        default=os.environ.get("TURN_GATE_EVENTS_PATH", str(core.DEFAULT_EVENTS_PATH)),
        help="path to turn-gate-events.jsonl",
    )
    args = parser.parse_args(argv)
    mode = core.resolve_mode(args.mode, env_var="CLAUDE_TURN_GATE_MODE", default="enforce")
    events_path: Path | None = None
    hook: dict[str, Any] | None = None

    try:
        events_path = Path(args.events_path).expanduser() if args.events_path else None
        parsed = json.load(sys.stdin)
        if not isinstance(parsed, dict):
            raise TypeError("hook payload must be a JSON object")
        hook = parsed
        stdout_payload, _ = evaluate_claude_hook_event(
            hook,
            mode=mode,
            events_path=events_path,
        )
        if stdout_payload:
            print(json.dumps(stdout_payload, separators=(",", ":")))
    except Exception:  # noqa: BLE001 — fail open with zero-raw-text error telemetry
        try:
            if events_path is None and args.events_path:
                events_path = Path(args.events_path).expanduser()
            if events_path is not None:
                ev = hook if isinstance(hook, dict) else {}
                stop_active = bool(ev.get("stop_hook_active", False))
                rec = core.build_event_record(
                    provider="claude",
                    model=str(ev.get("model") or "unknown"),
                    effort=str(ev.get("effort") or "unknown"),
                    session_id=str(ev.get("session_id") or ""),
                    turn_id=str(ev.get("turn_id") or ""),
                    hook_pass=2 if stop_active else 1,
                    mode=mode,
                    decision="allow",
                    would_block=False,
                    reason_code="adapter_error_fail_open",
                    active_session_children=0,
                    stop_hook_active=stop_active,
                )
                core.append_event_jsonl(events_path, rec)
        except Exception:  # noqa: BLE001 — never crash fail-open path
            pass
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
