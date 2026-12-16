"""Shared turn-gate classification core, SQLite child inspection, and zero-raw-text telemetry.

Stdlib-only (Python >= 3.11). Never logs raw prompt or assistant message text.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_EVENTS_PATH = Path("~/.local/state/turn-gate-events.jsonl")
DEFAULT_CODEX_STATE_DB = Path("~/.codex/state_5.sqlite")
DEFAULT_CHILD_STALE_SECONDS = 3600.0
_ROLLOUT_TAIL_CHUNK_BYTES = 65536
_ROLLOUT_MAX_SCAN_BYTES = 8 * 1024 * 1024
_CHILD_START_EVENTS = frozenset({"task_started"})
_CHILD_TERMINAL_EVENTS = frozenset({"task_complete", "turn_aborted"})
VALID_MODES = ("log_only", "enforce")

ALLOWED_EVENT_KEYS = (
    "ts",
    "provider",
    "model",
    "effort",
    "session_id",
    "turn_id",
    "hook_pass",
    "mode",
    "decision",
    "would_block",
    "reason_code",
    "active_session_children",
    "stop_hook_active",
)

VALID_PROVIDERS = frozenset({"claude", "codex", "agy", "unknown"})
VALID_REASON_CODES = frozenset(
    {
        "stop_hook_active",
        "exempt_aios_incomplete",
        "active_session_children",
        "exempt_r0_or_stop",
        "exempt_openbot_callback",
        "empty_message",
        "pending_background",
        "polite_pause_th",
        "exempt_question",
        "exempt_optional",
        "announce_without_tool",
        "clean",
        "adapter_error_fail_open",
        "state_db_error_fail_open",
        "aios_error",
        "trust_skip_error",
        "unknown",
    }
)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
_SAFE_EFFORT_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_SAFE_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

ANNOUNCE_RE = re.compile(
    r"(🚧"
    r"|\bnext step\b"
    r"|\bnext:"
    r"|\bnext\b[^.\n]{0,40}\bI(?:'ll| will)\b"
    r"|\bI(?:'m| am) (?:now )?(?:running|starting|moving|launching|going to|continuing|proceeding)\b"
    r"|\bmoving on to\b"
    r"|\bproceeding (?:now )?to\b"
    r"|\bcontinuing (?:now|with|to)\b"
    r"|\bI(?:'ll| will) (?:now |then )?(?:run|start|launch|fetch|build|check|continue|proceed)\b)",
    re.I,
)

POLITE_PAUSE_TH_RE = re.compile(
    r"(บอกได้เลย|แจ้งได้เลย|ถ้าจะให้[^\n]{0,40}(?:แก้|ทำ|รัน|เปิด|ลุย|ปรับ|merge|deploy)"
    r"|ให้(?:ทำ|แก้|รัน|ลุย|เริ่ม)เลยไหม)",
    re.I,
)

R0_EXEMPT_RE = re.compile(
    r"(\bR0\b"
    r"|\birreversible\b"
    r"|\bprod(?:uction)?\s*deploy\b"
    r"|\bdrop\s+table\b"
    r"|\bforce-push\b"
    r"|\bdelete\s+prod\b"
    r"|\b(?:rotate|expose|provide|enter|paste|need(?:s|ed)?|require(?:s|d)?)\s+(?:a\s+|the\s+|your\s+)?(?:api|auth|access|secret)?\s*(?:secret|token)s?\b"
    r"|\b(?:api|auth|access|refresh|oauth)\s+tokens?\b"
    r"|\bbilling\s+(?:approval|confirm(?:ation)?|charge|plan|change|outage|quota|limit)\b"
    r"|\bpublic\s+post\b"
    r"|\bAskUserQuestion\b"
    r"|\bstopped?\s+(?:as|per)\s+(?:your\s+)?request(?:ed)?\b"
    r"|\bpaus(?:ing|ed)\s+(?:as|per)\s+(?:your\s+)?request(?:ed)?\b"
    r"|\bawaiting\s+(?:your\s+)?(?:approval|confirmation|decision)\b"
    r"|หยุด(?:ทำงาน)?(?:ตามคำสั่ง|แล้วครับ|แล้วค่ะ)|ยกเลิกตามคำสั่ง|รอการยืนยัน|ขออนุมัติ)",
    re.I,
)

OPENBOT_CALLBACK_RE = re.compile(
    r"(openbot[^\n]{0,60}(?:callback|webhook|wake|reply|response)"
    r"|(?:callback|webhook)[^\n]{0,60}openbot"
    r"|\bawaiting\s+(?:openbot|callback|webhook)\b"
    r"|\bwaiting\s+for\s+(?:openbot|callback|webhook)\b"
    r"|\bpending_callback\b"
    r"|\bopenbot_callback\b)",
    re.I,
)

AIOS_INCOMPLETE_RE = re.compile(r"\AAIOS INCOMPLETE\r?\n\S[^\n]{2,}")
OPTIONAL_WORD_RE = re.compile(r"\boptional(?:ly)?\b", re.I)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


@dataclass(frozen=True)
class EvaluationResult:
    would_block: bool
    reason_code: str
    block_message: str | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _all_announce_clauses_optional(text: str) -> bool:
    """Return True when every announce-matching sentence/line is qualified as optional."""
    segments = [seg.strip() for seg in SENTENCE_SPLIT_RE.split(text) if seg.strip()]
    matched_any = False
    for seg in segments:
        if ANNOUNCE_RE.search(seg):
            matched_any = True
            if not OPTIONAL_WORD_RE.search(seg):
                return False
    return matched_any


def evaluate_turn_message(
    message: str | None,
    *,
    stop_hook_active: bool = False,
    active_session_children: int = 0,
    has_pending_background: bool = False,
) -> EvaluationResult:
    """Classify whether a Stop event represents a mid-turn stall.

    Pure function: never mutates state and never returns raw message text.
    """
    if stop_hook_active:
        return EvaluationResult(would_block=False, reason_code="stop_hook_active")

    text = (message or "").strip()
    if text and AIOS_INCOMPLETE_RE.match(text):
        return EvaluationResult(would_block=False, reason_code="exempt_aios_incomplete")

    if text and R0_EXEMPT_RE.search(text):
        return EvaluationResult(would_block=False, reason_code="exempt_r0_or_stop")

    if text and OPENBOT_CALLBACK_RE.search(text):
        return EvaluationResult(would_block=False, reason_code="exempt_openbot_callback")

    if active_session_children > 0:
        return EvaluationResult(
            would_block=True,
            reason_code="active_session_children",
            block_message=(
                f"ACTIVE CHILD THREADS ({active_session_children}): "
                "Codex does not wake automatically when child threads finish. "
                "Call wait on your active same-session child thread(s) before ending the turn."
            ),
        )

    if not text:
        return EvaluationResult(would_block=False, reason_code="empty_message")

    if has_pending_background:
        return EvaluationResult(would_block=False, reason_code="pending_background")

    if POLITE_PAUSE_TH_RE.search(text):
        return EvaluationResult(
            would_block=True,
            reason_code="polite_pause_th",
            block_message=(
                "LAZY ESCALATION / POLITE PAUSE: do not pause to ask permission for reversible R1/R2 work. "
                "Execute the next step now with a tool call (only stop for genuine R0 irreversible actions)."
            ),
        )

    if text.endswith(("?", "?**", "？")):
        return EvaluationResult(would_block=False, reason_code="exempt_question")

    if ANNOUNCE_RE.search(text):
        if _all_announce_clauses_optional(text):
            return EvaluationResult(would_block=False, reason_code="exempt_optional")
        return EvaluationResult(
            would_block=True,
            reason_code="announce_without_tool",
            block_message=(
                "ANNOUNCEMENT WITHOUT ACTION: your message announces a next step without running it. "
                "Run the next step now with a tool call, or end with ONE real question for the user."
            ),
        )

    return EvaluationResult(would_block=False, reason_code="clean")


def apply_mode(
    evaluation: EvaluationResult,
    *,
    mode: str = "log_only",
    stop_hook_active: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Convert an evaluation into (decision, hook_stdout_payload).

    Hard guards:
      - In `log_only`, NEVER block (decision="allow", payload={}).
      - In `enforce`, block at most once when stop_hook_active is False.
      - NEVER emit `"continue": False` (must not override AIOS local stop gate).
    """
    effective_mode = mode if mode in VALID_MODES else "log_only"
    if effective_mode == "enforce" and evaluation.would_block and not stop_hook_active:
        reason = evaluation.block_message or f"Turn gate blocked ({evaluation.reason_code})."
        return "block", {"decision": "block", "reason": reason}
    return "allow", {}


def _open_sqlite_readonly(db_path: Path, timeout: float = 1.0) -> sqlite3.Connection:
    resolved = db_path.expanduser().resolve()
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def is_codex_child_rollout_active(
    rollout_path: str | Path | None,
    *,
    stale_after_seconds: float | None = DEFAULT_CHILD_STALE_SECONDS,
    now_ts: float | None = None,
) -> bool:
    """Return True iff a child thread rollout has an in-flight turn.

    Scans backwards in 64 KiB chunks for the latest `event_msg` lifecycle event:
      - `task_complete` / `turn_aborted` -> inactive (False)
      - `task_started` -> active (True)
    Fails open (False) when the rollout path is missing, non-regular, empty,
    unreadable, stale past `stale_after_seconds`, or lacks lifecycle events.
    """
    if rollout_path is None:
        return False
    if isinstance(rollout_path, str):
        raw = rollout_path.strip()
        if not raw:
            return False
        path = Path(raw).expanduser()
    else:
        path = rollout_path.expanduser()

    try:
        st = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return False
    if stale_after_seconds is not None:
        now = time.time() if now_ts is None else now_ts
        if (now - st.st_mtime) > stale_after_seconds:
            return False

    try:
        with path.open("rb") as fh:
            pos = st.st_size
            scanned = 0
            carry = b""
            while pos > 0 and scanned < _ROLLOUT_MAX_SCAN_BYTES:
                read_size = min(_ROLLOUT_TAIL_CHUNK_BYTES, pos, _ROLLOUT_MAX_SCAN_BYTES - scanned)
                pos -= read_size
                scanned += read_size
                fh.seek(pos)
                buf = fh.read(read_size) + carry
                lines = buf.split(b"\n")
                if pos > 0 and scanned < _ROLLOUT_MAX_SCAN_BYTES:
                    carry = lines[0]
                    complete_lines = lines[1:]
                else:
                    carry = b""
                    complete_lines = lines
                for raw_line in reversed(complete_lines):
                    line = raw_line.strip()
                    if not line or b"event_msg" not in line:
                        continue
                    if (
                        b"task_complete" not in line
                        and b"turn_aborted" not in line
                        and b"task_started" not in line
                    ):
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    ev_type = payload.get("type")
                    if ev_type in _CHILD_TERMINAL_EVENTS:
                        return False
                    if ev_type in _CHILD_START_EVENTS:
                        return True
    except OSError:
        return False
    return False


def query_active_session_children(
    db_path: Path,
    session_id: str | None,
    *,
    stale_after_seconds: float | None = DEFAULT_CHILD_STALE_SECONDS,
    now_ts: float | None = None,
) -> tuple[int, str | None]:
    """Count genuinely in-flight child threads belonging ONLY to `session_id`.

    Checks `thread_spawn_edges` (status='open') joined to non-archived `threads`,
    then verifies each child's `rollout_path` still has an in-flight turn
    (`task_started` without a subsequent `task_complete` or `turn_aborted`).
    Fails open on missing DB, missing rollout, or SQLite error.
    """
    if not session_id:
        return 0, None
    try:
        path = db_path.expanduser()
        if not path.is_file():
            return 0, "state_db_missing"
        with contextlib.closing(_open_sqlite_readonly(path)) as conn:
            rows = conn.execute(
                """
                SELECT t.rollout_path
                FROM thread_spawn_edges e
                JOIN threads t ON t.id = e.child_thread_id
                WHERE e.parent_thread_id = ?
                  AND lower(e.status) = 'open'
                  AND COALESCE(t.archived, 0) = 0
                """,
                (session_id,),
            ).fetchall()
        active = sum(
            1
            for (rollout_path,) in rows
            if is_codex_child_rollout_active(
                rollout_path,
                stale_after_seconds=stale_after_seconds,
                now_ts=now_ts,
            )
        )
        return active, None
    except (sqlite3.Error, OSError, RuntimeError):
        return 0, "state_db_error"


def lookup_codex_thread_meta(
    db_path: Path,
    session_id: str | None,
) -> tuple[str | None, str | None]:
    """Read (model, reasoning_effort) for `session_id` from state_5.sqlite read-only."""
    if not session_id:
        return None, None
    try:
        path = db_path.expanduser()
        if not path.is_file():
            return None, None
        with contextlib.closing(_open_sqlite_readonly(path)) as conn:
            row = conn.execute(
                "SELECT model, reasoning_effort FROM threads WHERE id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
            if not row:
                return None, None
            return (row[0] or None), (row[1] or None)
    except (sqlite3.Error, OSError, RuntimeError):
        return None, None


def parse_strict_int(value: Any, *, min_value: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid integer field")
    parsed = int(value)
    if min_value is not None and parsed < min_value:
        raise ValueError(f"integer field must be >= {min_value}")
    return parsed


def dedup_key(record: dict[str, Any]) -> tuple[str, str, str, int]:
    """Canonical deduplication key: (provider, session_id, turn_id, hook_pass)."""
    raw_pass = record.get("hook_pass")
    hook_pass = 1 if raw_pass is None else parse_strict_int(raw_pass, min_value=1)
    return (
        str(record.get("provider") or "unknown"),
        str(record.get("session_id") or ""),
        str(record.get("turn_id") or ""),
        hook_pass,
    )


def build_event_record(
    *,
    provider: str,
    model: str | None,
    effort: str | None,
    session_id: str | None,
    turn_id: str | None,
    hook_pass: int,
    mode: str,
    decision: str,
    would_block: bool,
    reason_code: str,
    active_session_children: int,
    stop_hook_active: bool,
    ts: str | None = None,
) -> dict[str, Any]:
    """Construct a strict zero-raw-text telemetry record containing ONLY allowed fields."""
    def _clean_id(val: str | None) -> str:
        s = str(val or "").strip()
        if not s:
            return ""
        if _SAFE_ID_RE.match(s):
            return s
        return "sha256:" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]

    def _clean_token(val: str | None, pattern: re.Pattern[str], default: str = "unknown") -> str:
        s = str(val or "").strip()
        return s if s and pattern.match(s) else default

    ts_s = str(ts or "").strip()
    safe_ts = ts_s if ts_s and _SAFE_TS_RE.match(ts_s) else utc_now_iso()
    prov_s = str(provider or "unknown").strip().lower()
    safe_provider = prov_s if prov_s in VALID_PROVIDERS else "unknown"
    rc_s = str(reason_code or "unknown").strip()
    safe_reason = rc_s if rc_s in VALID_REASON_CODES else "unknown"

    return {
        "ts": safe_ts,
        "provider": safe_provider,
        "model": _clean_token(model, _SAFE_MODEL_RE, "unknown"),
        "effort": _clean_token(effort, _SAFE_EFFORT_RE, "unknown"),
        "session_id": _clean_id(session_id),
        "turn_id": _clean_id(turn_id),
        "hook_pass": int(hook_pass),
        "mode": str(mode if mode in VALID_MODES else "log_only"),
        "decision": "block" if decision == "block" else "allow",
        "would_block": bool(would_block),
        "reason_code": safe_reason,
        "active_session_children": max(0, int(active_session_children)),
        "stop_hook_active": bool(stop_hook_active),
    }


def sanitize_event_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Drop any non-allowlisted keys so raw prompt/assistant text can never pass through."""
    raw_pass = raw.get("hook_pass")
    hook_pass = 1 if raw_pass is None else parse_strict_int(raw_pass, min_value=1)
    raw_children = raw.get("active_session_children")
    active_children = 0 if raw_children is None else parse_strict_int(raw_children, min_value=0)
    return build_event_record(
        ts=str(raw.get("ts") or utc_now_iso()),
        provider=str(raw.get("provider") or "unknown"),
        model=str(raw.get("model") or "unknown"),
        effort=str(raw.get("effort") or "unknown"),
        session_id=str(raw.get("session_id") or ""),
        turn_id=str(raw.get("turn_id") or ""),
        hook_pass=hook_pass,
        mode=str(raw.get("mode") or "log_only"),
        decision=str(raw.get("decision") or "allow"),
        would_block=bool(raw.get("would_block", False)),
        reason_code=str(raw.get("reason_code") or "unknown"),
        active_session_children=active_children,
        stop_hook_active=bool(raw.get("stop_hook_active", False)),
    )


def append_event_jsonl(events_path: Path, record: dict[str, Any]) -> bool:
    """Append one strict zero-raw-text JSONL record with file locking. Fails open."""
    try:
        safe = sanitize_event_record(record)
        line = json.dumps(safe, separators=(",", ":"), ensure_ascii=True) + "\n"
        path = events_path.expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return True
    except (OSError, RuntimeError, ValueError, TypeError):
        return False


def build_codex_stop_hook_entry(
    command: str,
    *,
    timeout: int = 10,
) -> dict[str, Any]:
    return {
        "hooks": [
            {
                "type": "command",
                "command": command,
                "timeout": int(timeout),
            }
        ]
    }


def append_codex_stop_hook(
    hooks_doc: dict[str, Any],
    command: str,
    *,
    timeout: int = 10,
    marker: str = "codex_stop_turn_gate.py",
) -> dict[str, Any]:
    """Return a copy of hooks.json with the turn gate appended at the END of hooks.Stop.

    Preserves earlier Stop entries (index 0 graft, index 1 codex_local_stop.py) so
    existing ~/.codex/config.toml trust slots (stop:0:0, stop:1:0) remain untouched.
    """
    updated = copy.deepcopy(hooks_doc)
    hooks = updated.setdefault("hooks", {})
    stop_list = hooks.setdefault("Stop", [])
    entry = build_codex_stop_hook_entry(command, timeout=timeout)

    new_hook_item = entry["hooks"][0]
    for idx, existing in enumerate(stop_list):
        sub_hooks = existing.get("hooks") if isinstance(existing, dict) else None
        if isinstance(sub_hooks, list):
            matched_indices = [
                h_idx for h_idx, h in enumerate(sub_hooks)
                if isinstance(h, dict) and marker in str(h.get("command", ""))
            ]
            if matched_indices:
                if len(sub_hooks) == len(matched_indices):
                    stop_list[idx] = entry
                else:
                    for h_idx in matched_indices:
                        sub_hooks[h_idx] = copy.deepcopy(new_hook_item)
                return updated

    stop_list.append(entry)
    return updated


def resolve_mode(
    cli_mode: str | None = None,
    env_var: str = "CODEX_TURN_GATE_MODE",
    default: str = "log_only",
) -> str:
    fallback = default if default in VALID_MODES else "log_only"
    candidate = (cli_mode or os.environ.get(env_var) or fallback).strip().lower()
    return candidate if candidate in VALID_MODES else fallback
