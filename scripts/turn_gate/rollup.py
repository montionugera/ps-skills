"""Deterministic Turn Health telemetry aggregator for OpenBot Dashboard Page (openbot.dashboard_page).

Stdlib-only (Python >= 3.11). Guarantees:
  - Deduplication on (provider, session_id, turn_id, hook_pass) — 0 duplicate rows on re-runs.
  - Zero raw prompt or assistant text anywhere in JSON or summary output.
  - Proven turn-level data sources OR explicit "N/A" (never fabricated 0).
  - Exact denominators + explicit unlabeled count + 24h alert badge + fail-closed pre-enforce gate.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import core  # noqa: E402

SCHEMA_VERSION = "openbot.dashboard_page.turn_health.v1"
DEFAULT_LABELS_PATH = Path("~/.local/state/turn-gate-labels.jsonl")
DEFAULT_OPENBOT_DB = Path("~/OpenBot/Shared/Data/agent-data.db")
PROVIDERS = ("claude", "codex", "agy")
STALL_ALERT_THRESHOLD = 0.15
MIN_CODEX_TURNS_FOR_ENFORCE = 20

ERROR_REASON_CODES = frozenset(
    {
        "adapter_error_fail_open",
        "state_db_error_fail_open",
        "child_rollout_scan_incomplete_fail_open",
        "aios_error",
        "trust_skip_error",
    }
)

COMPACTION_MARKERS = frozenset(
    {
        "contextcompaction",
        "context_compaction",
        "compacted",
        "compaction",
    }
)


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _open_sqlite_readonly(db_path: Path, timeout: float = 1.0) -> sqlite3.Connection:
    resolved = db_path.expanduser().resolve()
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def load_deduped_events(
    events_path: Path | None,
    *,
    cutoff: datetime | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Load, sanitize, window-filter, and deduplicate turn-gate-events.jsonl.

    Returns (deduped_events_sorted, duplicates_dropped, invalid_lines_skipped).
    """
    if events_path is None:
        return [], 0, 0
    path = events_path.expanduser()
    if not path.is_file():
        return [], 0, 0

    by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    duplicates_dropped = 0
    invalid_lines = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                invalid_lines += 1
                continue
            if not isinstance(raw, dict):
                invalid_lines += 1
                continue

            ts_dt = parse_iso_utc(raw.get("ts"))
            if ts_dt is None:
                invalid_lines += 1
                continue
            if cutoff is not None and ts_dt < cutoff:
                continue
            if now is not None and ts_dt > now:
                continue

            try:
                safe = core.sanitize_event_record(raw)
                key: tuple[Any, ...] = core.dedup_key(safe)
            except (ValueError, TypeError):
                invalid_lines += 1
                continue

            # Separate AIOS/trust/adapter/state_db errors from normal events, while deduplicating identical error lines.
            if safe["reason_code"] in ERROR_REASON_CODES:
                key = ("error", *key, safe["reason_code"], safe["ts"])

            if key in by_key:
                duplicates_dropped += 1
                prev_dt = parse_iso_utc(by_key[key]["ts"])
                if prev_dt is None or ts_dt >= prev_dt:
                    by_key[key] = safe
            else:
                by_key[key] = safe

    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    ordered = sorted(
        by_key.values(),
        key=lambda r: (
            parse_iso_utc(r["ts"]) or epoch,
            r["provider"],
            r["session_id"],
            r["turn_id"],
            r["hook_pass"],
        ),
    )
    return ordered, duplicates_dropped, invalid_lines


def load_labels(labels_path: Path | None) -> dict[tuple[str, str, str, int], dict[str, str]]:
    """Load human/rule FP/TP labels keyed by (provider, session_id, turn_id, hook_pass)."""
    if labels_path is None:
        return {}
    path = labels_path.expanduser()
    if not path.is_file():
        return {}

    labels: dict[tuple[str, str, str, int], dict[str, str]] = {}
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("label") or "").strip().lower()
            if label not in ("fp", "tp"):
                continue
            source = str(raw.get("label_source") or "").strip().lower()
            if source not in ("human", "rule"):
                continue
            try:
                key = core.dedup_key(raw)
            except (ValueError, TypeError):
                continue
            labels[key] = {"label": label, "label_source": source}
    return labels


def query_codex_active_children_total(
    codex_state_db: Path | None,
    *,
    stale_after_seconds: float | None = core.DEFAULT_CHILD_STALE_SECONDS,
    now_ts: float | None = None,
    max_scan_bytes: int = core._ROLLOUT_MAX_SCAN_BYTES,
) -> int | str:
    """Count genuinely in-flight child threads of non-archived Codex parent sessions, or 'N/A'."""
    if codex_state_db is None:
        return "N/A"
    try:
        path = codex_state_db.expanduser()
        if not path.is_file():
            return "N/A"
        with contextlib.closing(_open_sqlite_readonly(path)) as conn:
            conn.text_factory = bytes
            rows = conn.execute(
                """
                SELECT typeof(child.rollout_path), child.rollout_path
                FROM thread_spawn_edges e
                JOIN threads child ON child.id = e.child_thread_id
                JOIN threads parent ON parent.id = e.parent_thread_id
                WHERE lower(e.status) = 'open'
                  AND COALESCE(child.archived, 0) = 0
                  AND COALESCE(parent.archived, 0) = 0
                """
            ).fetchall()
    except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError):
        return "N/A"

    active = 0
    for col_type, raw_blob in rows:
        rollout_path = core.decode_sqlite_text_path(col_type, raw_blob)
        if rollout_path is None:
            continue
        status = core.inspect_codex_child_rollout(
            rollout_path,
            stale_after_seconds=stale_after_seconds,
            now_ts=now_ts,
            max_scan_bytes=max_scan_bytes,
            deadline_monotonic=None,
        )
        if status == "unknown":
            return "N/A"
        if status == "active":
            active += 1
    return active


def _inspect_codex_compaction_records(
    codex_state_db: Path | None,
    codex_events: list[dict[str, Any]],
) -> tuple[bool, set[tuple[str, str]], int | str]:
    """Verify Codex turn-level compaction records from rollout files referenced by state_5.sqlite.

    Returns (proven, compaction_turn_keys, compaction_turns_excluded_or_na).
    If ANY evaluated Codex session lacks verifiable rollout turn records, returns (False, set(), "N/A")
    — never guesses 0.
    """
    if not codex_events or codex_state_db is None:
        return False, set(), "N/A"
    db_path = codex_state_db.expanduser()
    if not db_path.is_file():
        return False, set(), "N/A"

    evaluated_turns_by_session: dict[str, set[str]] = {}
    for ev in codex_events:
        sid = ev["session_id"]
        tid = ev["turn_id"]
        if not sid or not tid:
            return False, set(), "N/A"
        evaluated_turns_by_session.setdefault(sid, set()).add(tid)

    session_ids = sorted(evaluated_turns_by_session.keys())
    rollout_paths: dict[str, Path] = {}
    try:
        with contextlib.closing(_open_sqlite_readonly(db_path)) as conn:
            conn.text_factory = bytes
            placeholders = ",".join("?" for _ in session_ids)
            rows = conn.execute(
                f"SELECT id, typeof(rollout_path), rollout_path FROM threads WHERE id IN ({placeholders})",
                session_ids,
            ).fetchall()
            for row in rows:
                sid_raw, col_type, raw_blob = row
                sid_str = sid_raw.decode("utf-8", errors="ignore") if isinstance(sid_raw, bytes) else str(sid_raw or "")
                decoded = core.decode_sqlite_text_path(col_type, raw_blob)
                resolved = core.safe_resolve_rollout_path(decoded)
                if sid_str and resolved is not None:
                    rollout_paths[sid_str] = resolved
    except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError):
        return False, set(), "N/A"

    compaction_turns: set[tuple[str, str]] = set()
    for sid, expected_turns in evaluated_turns_by_session.items():
        rpath = rollout_paths.get(sid)
        if rpath is None:
            return False, set(), "N/A"

        verified_turn_ids: set[str] = set()
        saw_turn_schema = False
        try:
            if not rpath.is_file():
                return False, set(), "N/A"
            with rpath.open("rb") as fh:
                for raw_line in fh:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped.decode("utf-8"), parse_int=lambda s: int(s) if len(s) <= 64 else s)
                    except (UnicodeDecodeError, ValueError, RecursionError):
                        # Any undecodable record could conceal a compaction marker for an evaluated turn.
                        return False, set(), "N/A"
                    if not isinstance(obj, dict):
                        continue
                    top_type = str(obj.get("type") or "").lower()
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    p_type = str(payload.get("type") or "").lower()
                    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
                    item_type = str(item.get("type") or "").lower()
                    turn_id = str(payload.get("turn_id") or obj.get("turn_id") or "")

                    if top_type in COMPACTION_MARKERS or p_type in COMPACTION_MARKERS or item_type in COMPACTION_MARKERS:
                        # A compaction marker without a turn_id cannot be attributed to a specific turn -> N/A.
                        if not turn_id:
                            return False, set(), "N/A"
                        saw_turn_schema = True
                        verified_turn_ids.add(turn_id)
                        compaction_turns.add((sid, turn_id))
                    elif top_type == "event_msg" and p_type == "task_complete":
                        if turn_id:
                            saw_turn_schema = True
                            verified_turn_ids.add(turn_id)
        except OSError:
            return False, set(), "N/A"

        if not saw_turn_schema or not expected_turns.issubset(verified_turn_ids):
            return False, set(), "N/A"

    evaluated_turn_keys = {(sid, tid) for sid, tids in evaluated_turns_by_session.items() for tid in tids}
    excluded_count = len(compaction_turns & evaluated_turn_keys)
    return True, compaction_turns, excluded_count


def query_openbot_agy_sessions(
    openbot_db: Path | None,
    *,
    cutoff: datetime | None = None,
) -> dict[str, int | str]:
    """Read AGY session-level counts from OpenBot agent-data.db task_sessions (read-only)."""
    if openbot_db is None:
        return {"total_sessions": "N/A", "window_sessions": "N/A", "source_proven": False}
    try:
        path = openbot_db.expanduser()
        if not path.is_file():
            return {"total_sessions": "N/A", "window_sessions": "N/A", "source_proven": False}
        with contextlib.closing(_open_sqlite_readonly(path)) as conn:
            rows = conn.execute(
                "SELECT session_id, last_seen_at FROM task_sessions WHERE provider = 'agy'"
            ).fetchall()
            all_sessions: set[str] = set()
            window_sessions: set[str] = set()
            for sid, last_seen in rows:
                if not sid:
                    continue
                sid_s = str(sid)
                all_sessions.add(sid_s)
                if cutoff is None:
                    window_sessions.add(sid_s)
                else:
                    dt = parse_iso_utc(str(last_seen) if last_seen is not None else None)
                    if dt is not None and dt >= cutoff:
                        window_sessions.add(sid_s)
            return {
                "total_sessions": len(all_sessions),
                "window_sessions": len(window_sessions),
                "source_proven": True,
            }
    except (sqlite3.Error, OSError, RuntimeError):
        return {"total_sessions": "N/A", "window_sessions": "N/A", "source_proven": False}


def _event_turn_identity(ev: dict[str, Any], index: int) -> tuple[str, str]:
    tid = ev["turn_id"]
    if tid:
        return (ev["session_id"], tid)
    return (ev["session_id"], f"__unkeyed__:{ev['ts']}:{index}")


def _count_block_loops(events: list[dict[str, Any]]) -> int:
    blocks_per_turn: dict[tuple[str, str, str], int] = {}
    loop_turns: set[tuple[str, str, str]] = set()
    for idx, ev in enumerate(events):
        if ev["decision"] != "block":
            continue
        sid, tid = _event_turn_identity(ev, idx)
        tkey = (ev["provider"], sid, tid)
        blocks_per_turn[tkey] = blocks_per_turn.get(tkey, 0) + 1
        if ev["stop_hook_active"] or ev["hook_pass"] >= 2 or blocks_per_turn[tkey] > 1:
            loop_turns.add(tkey)
    return len(loop_turns)


def _aggregate_provider(
    provider: str,
    events: list[dict[str, Any]],
    labels: dict[tuple[str, str, str, int], dict[str, str]],
    *,
    codex_state_db: Path | None = None,
    openbot_db: Path | None = None,
    cutoff: datetime | None = None,
) -> dict[str, Any]:
    has_turn_events = len(events) > 0
    block_loop_count = _count_block_loops(events)
    aios_or_trust_error_count = sum(
        1
        for ev in events
        if ev["reason_code"] in ERROR_REASON_CODES or bool(ev.get("child_rollout_scan_incomplete"))
    )

    if not has_turn_events:
        base: dict[str, Any] = {
            "provider": provider,
            "turn_level_source_proven": False,
            "events_count": 0,
            "stall_rate": "N/A",
            "fp_rate": "N/A",
            "denominators": {
                "non_compaction_user_turns": "N/A",
                "compaction_turns_excluded": "N/A",
                "true_stalls": "N/A",
                "total_would_block_or_block": "N/A",
                "labeled_count": "N/A",
                "unlabeled_count": "N/A",
                "human_or_rule_labeled_fp": "N/A",
                "human_or_rule_labeled_tp": "N/A",
            },
            "block_loop_count": "N/A",
            "aios_or_trust_error_count": "N/A",
            "reason_breakdown": {},
        }
        if provider == "codex":
            base["active_session_children_total"] = query_codex_active_children_total(codex_state_db)
            base["compaction_source_proven"] = False
        if provider == "agy":
            base["session_level"] = query_openbot_agy_sessions(openbot_db, cutoff=cutoff)
        return base

    flagged = [ev for ev in events if ev["would_block"] or ev["decision"] == "block"]
    total_flagged = len(flagged)
    fp_count = 0
    tp_count = 0
    fp_keys: set[tuple[str, str, str, int]] = set()
    tp_keys: set[tuple[str, str, str, int]] = set()
    for ev in flagged:
        k = core.dedup_key(ev)
        lbl = labels.get(k)
        if lbl:
            if lbl["label"] == "fp":
                fp_count += 1
                fp_keys.add(k)
            elif lbl["label"] == "tp":
                tp_count += 1
                tp_keys.add(k)

    labeled_count = fp_count + tp_count
    unlabeled_count = total_flagged - labeled_count
    fp_rate: float | str = (
        round(fp_count / total_flagged, 6)
        if total_flagged > 0 and unlabeled_count == 0
        else "N/A"
    )

    reason_breakdown: dict[str, int] = {}
    for ev in events:
        rc = ev["reason_code"]
        reason_breakdown[rc] = reason_breakdown.get(rc, 0) + 1

    if provider == "codex":
        compaction_proven, compaction_turns, compaction_excluded = _inspect_codex_compaction_records(
            codex_state_db, events
        )
        if compaction_proven:
            all_turns = {(ev["session_id"], ev["turn_id"]) for ev in events if ev["session_id"] and ev["turn_id"]}
            non_compaction_turns = all_turns - compaction_turns
            non_compaction_count: int | str = len(non_compaction_turns)
            if unlabeled_count > 0:
                true_stalls: int | str = "N/A"
                stall_rate: float | str = "N/A"
            else:
                stall_turns = {
                    (ev["session_id"], ev["turn_id"])
                    for ev in flagged
                    if (ev["session_id"], ev["turn_id"]) in non_compaction_turns
                    and core.dedup_key(ev) in tp_keys
                }
                true_stalls = len(stall_turns)
                stall_rate = (
                    round(true_stalls / non_compaction_count, 6)
                    if non_compaction_count > 0
                    else "N/A"
                )
        else:
            non_compaction_count = "N/A"
            true_stalls = "N/A"
            stall_rate = "N/A"
    else:
        compaction_proven = True
        compaction_excluded = "N/A"
        all_turns = {_event_turn_identity(ev, i) for i, ev in enumerate(events)}
        non_compaction_count = len(all_turns)
        if unlabeled_count > 0:
            true_stalls = "N/A"
            stall_rate = "N/A"
        else:
            stall_turns = {
                _event_turn_identity(ev, i)
                for i, ev in enumerate(events)
                if (ev["would_block"] or ev["decision"] == "block") and core.dedup_key(ev) in tp_keys
            }
            true_stalls = len(stall_turns)
            stall_rate = (
                round(true_stalls / non_compaction_count, 6)
                if non_compaction_count > 0
                else "N/A"
            )

    result: dict[str, Any] = {
        "provider": provider,
        "turn_level_source_proven": True,
        "events_count": len(events),
        "stall_rate": stall_rate,
        "fp_rate": fp_rate,
        "denominators": {
            "non_compaction_user_turns": non_compaction_count,
            "compaction_turns_excluded": compaction_excluded,
            "true_stalls": true_stalls,
            "total_would_block_or_block": total_flagged,
            "labeled_count": labeled_count,
            "unlabeled_count": unlabeled_count,
            "human_or_rule_labeled_fp": fp_count,
            "human_or_rule_labeled_tp": tp_count,
        },
        "block_loop_count": block_loop_count,
        "aios_or_trust_error_count": aios_or_trust_error_count,
        "reason_breakdown": dict(sorted(reason_breakdown.items())),
    }
    if provider == "codex":
        result["active_session_children_total"] = query_codex_active_children_total(codex_state_db)
        result["compaction_source_proven"] = compaction_proven
    if provider == "agy":
        result["session_level"] = query_openbot_agy_sessions(openbot_db, cutoff=cutoff)
    return result


def evaluate_pre_enforce_gate(
    codex_metrics: dict[str, Any],
    *,
    headless_hook_proof: bool = False,
    zero_aios_regression_proof: bool = False,
) -> dict[str, Any]:
    """Fail-closed Phase 3 enforce-readiness gate (never flips enforce automatically)."""
    denom = codex_metrics["denominators"]
    total_wb = denom["total_would_block_or_block"]
    unlabeled = denom["unlabeled_count"]
    non_compaction = denom["non_compaction_user_turns"]
    fp_rate = codex_metrics["fp_rate"]
    block_loops = codex_metrics["block_loop_count"]
    errors = codex_metrics["aios_or_trust_error_count"]
    has_block_loops = isinstance(block_loops, int) and block_loops > 0
    has_errors = isinstance(errors, int) and errors > 0

    blocking_reasons: list[str] = []
    if has_block_loops:
        blocking_reasons.append("block_loop_gt_0")
    if has_errors:
        blocking_reasons.append("aios_or_trust_error_gt_0")
    if not isinstance(total_wb, int) or total_wb <= 0:
        blocking_reasons.append("total_would_block_is_zero")
    if not isinstance(unlabeled, int) or unlabeled > 0:
        blocking_reasons.append("unlabeled_would_block_gt_0")
    if not isinstance(non_compaction, int) or non_compaction < MIN_CODEX_TURNS_FOR_ENFORCE:
        blocking_reasons.append("non_compaction_codex_turns_lt_20")
    if not headless_hook_proof:
        blocking_reasons.append("missing_headless_hook_proof")
    if not zero_aios_regression_proof:
        blocking_reasons.append("missing_zero_aios_regression_proof")

    if isinstance(fp_rate, float):
        if fp_rate >= 0.05:
            blocking_reasons.append("fp_rate_ge_5pct")
        elif fp_rate >= 0.02:
            blocking_reasons.append("fp_rate_between_2pct_and_5pct")
    else:
        blocking_reasons.append("fp_rate_na")

    if (
        has_block_loops
        or has_errors
        or (isinstance(fp_rate, float) and isinstance(unlabeled, int) and unlabeled == 0 and fp_rate >= 0.05)
    ):
        status = "stop_and_rollback"
    elif (
        isinstance(fp_rate, float)
        and isinstance(total_wb, int)
        and total_wb > 0
        and isinstance(unlabeled, int)
        and unlabeled == 0
        and 0.02 <= fp_rate < 0.05
    ):
        status = "tune_patterns_log_only"
    elif not blocking_reasons:
        status = "ready_for_audy_gate"
    else:
        status = "hold_log_only"

    return {
        "eligible_for_enforce": len(blocking_reasons) == 0,
        "status": status,
        "blocking_reasons": blocking_reasons,
    }


def build_dashboard_payload(
    *,
    events_path: Path | None = core.DEFAULT_EVENTS_PATH,
    labels_path: Path | None = DEFAULT_LABELS_PATH,
    codex_state_db: Path | None = core.DEFAULT_CODEX_STATE_DB,
    openbot_db: Path | None = DEFAULT_OPENBOT_DB,
    window_hours: int = 24,
    now_iso: str | None = None,
    recent_limit: int = 50,
    headless_hook_proof: bool = False,
    zero_aios_regression_proof: bool = False,
) -> dict[str, Any]:
    """Build deterministic JSON contract for OpenBot Dashboard Page (openbot.dashboard_page)."""
    now_dt = parse_iso_utc(now_iso) if now_iso else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    cutoff_dt = now_dt - timedelta(hours=max(1, int(window_hours)))

    deduped, duplicates_dropped, invalid_lines = load_deduped_events(
        events_path,
        cutoff=cutoff_dt,
        now=now_dt,
    )
    labels = load_labels(labels_path)

    by_provider: dict[str, list[dict[str, Any]]] = {p: [] for p in PROVIDERS}
    unknown_provider_events = 0
    for ev in deduped:
        prov = ev["provider"]
        if prov in by_provider:
            by_provider[prov].append(ev)
        else:
            unknown_provider_events += 1

    providers_summary: dict[str, dict[str, Any]] = {}
    alert_reasons: list[str] = []
    for prov in PROVIDERS:
        metrics = _aggregate_provider(
            prov,
            by_provider.get(prov, []),
            labels,
            codex_state_db=codex_state_db if prov == "codex" else None,
            openbot_db=openbot_db if prov == "agy" else None,
            cutoff=cutoff_dt,
        )
        providers_summary[prov] = metrics
        sr = metrics["stall_rate"]
        if isinstance(sr, float) and sr > STALL_ALERT_THRESHOLD:
            alert_reasons.append(f"{prov}:stall_rate_gt_15pct")
        if isinstance(metrics["block_loop_count"], int) and metrics["block_loop_count"] > 0:
            alert_reasons.append(f"{prov}:block_loop_gt_0")
        if isinstance(metrics["aios_or_trust_error_count"], int) and metrics["aios_or_trust_error_count"] > 0:
            alert_reasons.append(f"{prov}:aios_or_trust_error_gt_0")

    recent_events: list[dict[str, Any]] = []
    for ev in deduped[-max(0, int(recent_limit)):]:
        row = dict(ev)
        lbl = labels.get(core.dedup_key(ev))
        row["fp_label"] = lbl["label"] if lbl else "unlabeled"
        recent_events.append(row)

    pre_enforce = evaluate_pre_enforce_gate(
        providers_summary["codex"],
        headless_hook_proof=headless_hook_proof,
        zero_aios_regression_proof=zero_aios_regression_proof,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "surface": "openbot.dashboard_page",
        "generated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_hours": int(window_hours),
        "meta": {
            "total_deduped_events": len(deduped),
            "duplicates_dropped": duplicates_dropped,
            "invalid_lines_skipped": invalid_lines,
            "unknown_provider_events_ignored": unknown_provider_events,
            "zero_raw_text": True,
        },
        "alerts": {
            "status": "alert" if alert_reasons else "ok",
            "badge": "ALERT" if alert_reasons else "OK",
            "reasons": alert_reasons,
        },
        "providers": providers_summary,
        "pre_enforce_gate": pre_enforce,
        "recent_events": recent_events,
    }


def _fmt_pct(val: float | str) -> str:
    if isinstance(val, (int, float)):
        return f"{val * 100:.1f}%"
    return str(val)


def format_summary(payload: dict[str, Any]) -> str:
    """Render deterministic plain-text summary table for CLI/dashboard debugging (zero raw text)."""
    alerts = payload["alerts"]
    lines = [
        f"Turn Health ({payload['window_hours']}h) | Badge: {alerts['badge']} | "
        f"Events: {payload['meta']['total_deduped_events']} (dups dropped: {payload['meta']['duplicates_dropped']})",
    ]
    if alerts["reasons"]:
        lines.append(f"Alert reasons: {', '.join(alerts['reasons'])}")
    lines.append(
        "Provider | Turn Source | Stall Rate | FP Rate | Non-Compact Turns | Would-Block | Unlabeled | Block Loops | Errors"
    )
    for prov in PROVIDERS:
        m = payload["providers"][prov]
        d = m["denominators"]
        src = "proven" if m["turn_level_source_proven"] else "N/A"
        lines.append(
            f"{prov:<8} | {src:<11} | {_fmt_pct(m['stall_rate']):<10} | {_fmt_pct(m['fp_rate']):<7} | "
            f"{str(d['non_compaction_user_turns']):<17} | {str(d['total_would_block_or_block']):<11} | "
            f"{str(d['unlabeled_count']):<9} | {str(m['block_loop_count']):<11} | {m['aios_or_trust_error_count']}"
        )
    agy_sess = payload["providers"]["agy"].get("session_level", {})
    lines.append(
        f"AGY session-level (task_sessions): window={agy_sess.get('window_sessions', 'N/A')} "
        f"total={agy_sess.get('total_sessions', 'N/A')}"
    )
    gate = payload["pre_enforce_gate"]
    lines.append(
        f"Pre-Enforce Gate: {gate['status']} (eligible={gate['eligible_for_enforce']}, "
        f"blockers={','.join(gate['blocking_reasons']) or 'none'})"
    )
    return "\n".join(lines)
