#!/usr/bin/env python3
"""Codex Stop Turn Gate — starts strictly in log_only mode.

Appended at the END of hooks.Stop in ~/.codex/hooks.json (after graft and
codex_local_stop.py) so existing config.toml trust slots (stop:0:0, stop:1:0)
and AIOS local-stop blocking behavior remain intact.

Hard guards:
  - Default mode is strictly `log_only` (records would_block without blocking).
  - NEVER emits `continue: false`.
  - Fails open ONLY on this turn-gate check (prints `{}` and exits 0 on errors).
  - Logs zero raw prompt or assistant text to turn-gate-events.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import core  # noqa: E402


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            val = block.get("text") or block.get("content") or ""
            if isinstance(val, str) and val:
                parts.append(val)
    return "\n".join(parts)


def _read_codex_rollout_context(
    transcript_path: str | None,
    turn_id: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Read (last_assistant_message, model, effort) from Codex rollout JSONL in memory only."""
    path = core.safe_resolve_rollout_path(transcript_path)
    if path is None:
        return None, None, None

    last_message: str | None = None
    model: str | None = None
    effort: str | None = None
    in_turn = not bool(turn_id)

    try:
        if not path.is_file():
            return None, None, None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line, parse_int=lambda s: int(s) if len(s) <= 64 else s)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                kind = obj.get("type")
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue

                if kind == "turn_context":
                    if payload.get("model"):
                        model = str(payload["model"])
                    if payload.get("effort"):
                        effort = str(payload["effort"])
                    continue

                if kind == "event_msg":
                    ev_type = payload.get("type")
                    raw_ev_turn = payload.get("turn_id")
                    has_ev_turn = raw_ev_turn is not None and raw_ev_turn != ""
                    ev_turn_matches = isinstance(raw_ev_turn, str) and raw_ev_turn == turn_id
                    if turn_id and has_ev_turn:
                        in_turn = ev_turn_matches
                    if ev_type == "task_complete" and (
                        not turn_id or (ev_turn_matches if has_ev_turn else in_turn)
                    ):
                        msg = payload.get("last_agent_message")
                        if isinstance(msg, str) and msg.strip():
                            last_message = msg
                    continue

                if kind == "response_item" and payload.get("type") == "message":
                    raw_item_turn = payload.get("turn_id")
                    has_item_turn = raw_item_turn is not None and raw_item_turn != ""
                    if turn_id and has_item_turn:
                        if not (isinstance(raw_item_turn, str) and raw_item_turn == turn_id):
                            continue
                    if in_turn and payload.get("role") == "assistant":
                        text = _extract_content_text(payload.get("content"))
                        if text.strip():
                            last_message = text
    except (OSError, ValueError, RuntimeError, RecursionError):
        return last_message, model, effort

    return last_message, model, effort


def evaluate_codex_hook_event(
    event: dict[str, Any],
    *,
    mode: str = "log_only",
    state_db: Path = core.DEFAULT_CODEX_STATE_DB,
    events_path: Path | None = core.DEFAULT_EVENTS_PATH,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate a Codex Stop hook event and emit one zero-raw-text telemetry record.

    Returns (hook_stdout_payload, telemetry_record).
    """
    session_id = str(event.get("session_id") or "")
    turn_id = str(event.get("turn_id") or "")
    stop_hook_active = bool(event.get("stop_hook_active", False))
    raw_pass = event.get("hook_pass")
    hook_pass = (
        int(raw_pass)
        if (isinstance(raw_pass, int) and not isinstance(raw_pass, bool) and raw_pass >= 1)
        else (2 if stop_hook_active else 1)
    )

    message = event.get("last_assistant_message")
    if not isinstance(message, str):
        message = ""

    model = str(event.get("model") or "") or None
    effort = str(event.get("effort") or event.get("reasoning_effort") or "") or None

    if not message.strip() or not model or not effort:
        rollout_msg, rollout_model, rollout_effort = _read_codex_rollout_context(
            event.get("transcript_path"),
            turn_id or None,
        )
        if not message.strip() and rollout_msg:
            message = rollout_msg
        if not model and rollout_model:
            model = rollout_model
        if not effort and rollout_effort:
            effort = rollout_effort

    if not model or not effort:
        db_model, db_effort = core.lookup_codex_thread_meta(state_db, session_id or None)
        model = model or db_model
        effort = effort or db_effort

    active_children, db_err = core.query_active_session_children(state_db, session_id or None)
    evaluation = core.evaluate_turn_message(
        message,
        stop_hook_active=stop_hook_active,
        active_session_children=active_children,
        has_pending_background=False,
    )

    scan_incomplete = db_err == "child_rollout_scan_incomplete"
    reason_code = evaluation.reason_code
    if db_err == "state_db_error" and not evaluation.would_block and not stop_hook_active:
        reason_code = "state_db_error_fail_open"
    elif scan_incomplete and not evaluation.would_block and not stop_hook_active:
        reason_code = "child_rollout_scan_incomplete_fail_open"

    effective_mode = mode if mode in core.VALID_MODES else "log_only"
    decision, stdout_payload = core.apply_mode(
        evaluation,
        mode=effective_mode,
        stop_hook_active=stop_hook_active,
    )
    # Hard guard: never emit continue: false under any circumstance.
    stdout_payload.pop("continue", None)

    record = core.build_event_record(
        provider="codex",
        model=model,
        effort=effort,
        session_id=session_id,
        turn_id=turn_id,
        hook_pass=hook_pass,
        mode=effective_mode,
        decision=decision,
        would_block=evaluation.would_block,
        reason_code=reason_code,
        active_session_children=active_children,
        child_rollout_scan_incomplete=scan_incomplete,
        stop_hook_active=stop_hook_active,
    )
    if events_path is not None:
        core.append_event_jsonl(events_path, record)
    return stdout_payload, record


def _fail_open_record(
    *,
    mode: str,
    event: dict[str, Any] | None,
    events_path: Path | None,
) -> dict[str, Any]:
    ev = event if isinstance(event, dict) else {}
    stop_hook_active = bool(ev.get("stop_hook_active", False))
    record = core.build_event_record(
        provider="codex",
        model=str(ev.get("model") or "unknown"),
        effort=str(ev.get("effort") or ev.get("reasoning_effort") or "unknown"),
        session_id=str(ev.get("session_id") or ""),
        turn_id=str(ev.get("turn_id") or ""),
        hook_pass=2 if stop_hook_active else 1,
        mode=mode if mode in core.VALID_MODES else "log_only",
        decision="allow",
        would_block=False,
        reason_code="adapter_error_fail_open",
        active_session_children=0,
        stop_hook_active=stop_hook_active,
    )
    if events_path is not None:
        core.append_event_jsonl(events_path, record)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="codex-stop-turn-gate",
        description="Codex Stop turn gate (default log_only, fail-open, zero raw text).",
    )
    parser.add_argument(
        "--mode",
        choices=core.VALID_MODES,
        default=None,
        help="gate mode (default CODEX_TURN_GATE_MODE or log_only)",
    )
    parser.add_argument(
        "--state-db",
        default=os.environ.get("CODEX_STATE_DB", str(core.DEFAULT_CODEX_STATE_DB)),
        help="path to Codex state_5.sqlite (read-only)",
    )
    parser.add_argument(
        "--events-path",
        default=os.environ.get("TURN_GATE_EVENTS_PATH", str(core.DEFAULT_EVENTS_PATH)),
        help="path to turn-gate-events.jsonl",
    )
    args = parser.parse_args(argv)

    mode = core.resolve_mode(args.mode, env_var="CODEX_TURN_GATE_MODE")
    state_db: Path = core.DEFAULT_CODEX_STATE_DB
    events_path: Path | None = None
    event: dict[str, Any] | None = None
    try:
        state_db = Path(args.state_db).expanduser()
        events_path = Path(args.events_path).expanduser() if args.events_path else None
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError("empty stdin")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise TypeError("hook payload must be a JSON object")
        event = parsed
        stdout_payload, _ = evaluate_codex_hook_event(
            event,
            mode=mode,
            state_db=state_db,
            events_path=events_path,
        )
    except Exception:  # noqa: BLE001 — hard guardrail: fail-open ONLY on turn-gate errors.
        try:
            if events_path is None and args.events_path:
                events_path = Path(args.events_path).expanduser()
            _fail_open_record(mode=mode, event=event, events_path=events_path)
        except Exception:  # noqa: BLE001 — never crash fail-open path
            pass
        stdout_payload = {}

    print(json.dumps(stdout_payload, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
