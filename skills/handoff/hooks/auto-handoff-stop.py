#!/usr/bin/env python3
# ~/.claude/skills/handoff/hooks/auto-handoff-stop.py
# Symlinked from ~/.claude/hooks/auto-handoff-stop.py and ~/.gemini/config/hooks/auto-handoff-stop.py
#
# Dual-harness Stop hook (Claude Code + Antigravity / AGY):
# When session context exceeds the threshold, instruct the agent to run the handoff
# skill (one-shot per session/conversation).
#
# Past the threshold the hook waits for a safe point: it does not fire while this
# session has background work still running or the working tree has uncommitted
# tracked changes. Past the hard cap it fires regardless, so it cannot wait forever.
#
# Env overrides:
#   CLAUDE_AUTO_HANDOFF_THRESHOLD / AGY_AUTO_HANDOFF_THRESHOLD
#       token threshold (default 320000 for Claude, 380000 for AGY)
#   CLAUDE_AUTO_HANDOFF_HARD_CAP / AGY_AUTO_HANDOFF_HARD_CAP
#       fire regardless of the safe point (default 1.5 x threshold for Claude, 520000 for AGY)
#   CLAUDE_AUTO_HANDOFF_MIN_DELTA / AGY_AUTO_HANDOFF_MIN_DELTA
#       minimum active session growth before auto-handoff fires (default 100000)
#   CLAUDE_AUTO_HANDOFF=0 / AGY_AUTO_HANDOFF=0
#       disable entirely
#   OPENBOT_AGENT_PROCESS (set, not 0)
#       disable: OpenBot agents manage their own compaction and reloads
#   CLAUDE_AUTO_HANDOFF_REFIRE_STEP
#       remind again after this much growth past the last fire (default 25000)
#   CLAUDE_AUTO_HANDOFF_NOTICES=1 / AGY_AUTO_HANDOFF_NOTICES=1
#       send the two intermediate messages (drain notice, retired reminder);
#       defaults OFF (== "1", log only) in both Claude and AGY so drain-notice
#       never strands a session mid-feature or wakes an agent waiting on tasks.
#   CLAUDE_AUTO_HANDOFF_LOG
#       decision log (default ~/.claude/logs/auto-handoff.log)
#   CLAUDE_AUTO_HANDOFF_STATE_DIR
#       where the per-session marker files live (default /tmp)
#   AGY_APP_DATA_DIR / ANTIGRAVITY_APP_DATA_DIR
#       override Antigravity app data root (default ~/.gemini/antigravity-cli and ~/.gemini/antigravity)

import json
import os
import pathlib
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from handoff_usage import (
    BYTES_PER_TOKEN,
    append_agy_chatlog,
    compute_work_delta_blocked,
    dirty_tree,
    env_int,
    is_agy_payload,
    is_delegated_subagent,
    midturn_levels,
    min_work_delta,
    resolve_agy_transcript_and_bytes,
    safe_point_blocked,
    scan_transcript_detailed,
    stop_thresholds,
    transcript_last_model,
    usage_context,
)

# Antigravity (AGY) Stop hook sends camelCase terminationReason values.
# Natural model stops in AGY emit "NO_TOOL_CALL" (or legacy "model_stop");
# budget/invocation caps emit "MAX_TOKEN_BUDGET_EXCEEDED" / "MAX_INVOCATIONS".
ALLOWED_AGY_TERMINATION_REASONS = (
    "NO_TOOL_CALL",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "MAX_INVOCATIONS",
    "model_stop",
)

REFIRE_STEP = env_int("CLAUDE_AUTO_HANDOFF_REFIRE_STEP", 25000)
LOG = os.environ.get("CLAUDE_AUTO_HANDOFF_LOG") or os.path.expanduser("~/.claude/logs/auto-handoff.log")
STATE_DIR = pathlib.Path(os.environ.get("CLAUDE_AUTO_HANDOFF_STATE_DIR") or "/tmp")
HANDOFF_SCRIPT = os.path.expanduser("~/.claude/skills/handoff/scripts/herdr-handoff.sh")

# Text that tells the owner a handoff is happening (checked only when none ran).
HANDOFF_CLAIM = re.compile(
    r"(?:next step|work) (?:happens|continues|moved) in the new tab|handing off now",
    re.I,
)


def log(session_id, context, decision, why, notices=False):
    """One line per decision taken at or over the threshold; never raises."""
    try:
        d = os.path.dirname(LOG)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": session_id,
                                "context": context, "decision": decision, "why": why,
                                "notices": notices, "dry_run": not notices}) + "\n")
    except Exception:
        pass


def noticed_without_handoff(session_id):
    """True when the log holds a midturn or drain notice for this session and no handoff
    (the transcript's banner check is the caller's)."""
    seen = set()
    try:
        with open(LOG, encoding="utf-8", errors="replace") as f:
            for line in f:
                if session_id not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("session") == session_id:
                    seen.add(rec.get("decision"))
    except OSError:
        return False
    return "handoff" not in seen and bool(seen & {"midturn-notice", "drain-notice"})


def mark(path, context):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(context))
    except Exception:
        pass


def state_writable():
    probe = STATE_DIR / f".probe-{os.getpid()}"
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        probe.write_text("")
        probe.unlink()
        return True
    except Exception:
        return False


def emit_decision(is_agy, reason):
    """Emit harness-appropriate Stop decision JSON (`continue` for AGY, `block` for Claude)."""
    decision = "continue" if is_agy else "block"
    print(json.dumps({"decision": decision, "reason": reason}))


def emit_noop(is_agy):
    """AGY hooks expect `{}` on stdout when no action is taken; Claude expects empty stdout."""
    if is_agy:
        print("{}")


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return

    if not isinstance(data, dict):
        return

    is_agy = is_agy_payload(data)

    if (
        os.environ.get("CLAUDE_AUTO_HANDOFF") == "0"
        or (is_agy and os.environ.get("AGY_AUTO_HANDOFF") == "0")
        or os.environ.get("OPENBOT_AGENT_PROCESS", "0") not in ("", "0")
    ):
        emit_noop(is_agy)
        return

    if data.get("agent_id") or data.get("parentConversationId"):
        emit_noop(is_agy)
        return

    if is_agy:
        term_reason = data.get("terminationReason")
        if term_reason is not None and term_reason not in ALLOWED_AGY_TERMINATION_REASONS:
            emit_noop(True)
            return
        threshold, hard_cap = stop_thresholds(is_agy=True)
        notices = (
            os.environ.get("AGY_AUTO_HANDOFF_NOTICES") == "1"
            if "AGY_AUTO_HANDOFF_NOTICES" in os.environ
            else os.environ.get("CLAUDE_AUTO_HANDOFF_NOTICES") == "1"
        )
        raw_session_id = data.get("conversationId") or data.get("session_id") or "unknown"
        session_id = "".join(c for c in str(raw_session_id) if c.isalnum() or c in "-_") or "unknown"
        workspaces = data.get("workspacePaths") or []
        non_skill_workspaces = [
            w for w in workspaces
            if not str(w).rstrip("/").endswith(("/skills", "/.gemini/skills", "/.agents/skills"))
        ]
        cwd = data.get("cwd") or (
            non_skill_workspaces[0] if non_skill_workspaces else (workspaces[0] if workspaces else None)
        )
        transcript, total_bytes = resolve_agy_transcript_and_bytes(data, session_id)
        if is_delegated_subagent(data, transcript=transcript, session_id=session_id):
            emit_noop(True)
            return
        usage, running, last_text, banner, first_ctx, usage_count, is_handoff_boot, daemons = scan_transcript_detailed(transcript)
        context = (usage_context(usage) if usage else 0) or (total_bytes // BYTES_PER_TOKEN)
        if context <= 0:
            emit_noop(True)
            return
        prefix = "agy-auto-handoff"
    else:
        threshold, hard_cap = stop_thresholds(is_agy=False)
        notices = os.environ.get("CLAUDE_AUTO_HANDOFF_NOTICES") == "1"
        transcript = data.get("transcript_path")
        raw_session_id = data.get("session_id") or "unknown"
        session_id = "".join(c for c in str(raw_session_id) if c.isalnum() or c in "-_") or "unknown"
        cwd = data.get("cwd")
        if not transcript or not os.path.isfile(transcript):
            return
        if is_delegated_subagent(data, transcript=transcript, session_id=session_id):
            return
        usage, running, last_text, banner, first_ctx, usage_count, is_handoff_boot, daemons = scan_transcript_detailed(transcript)
        if not usage:
            return
        context = usage_context(usage)
        prefix = "claude-auto-handoff"

    # stop_hook_active is not an early exit: another Stop hook (mesh guard, prompt-type verify)
    # may have blocked, and our own drain continuation is the "next clean stop" its notice
    # promises. Loops stay bounded by our markers: .drain (unsafe again -> silent), .flag/.refire.
    # Those markers are the only bound, so when they cannot be written (full disk) never re-block.
    if data.get("stop_hook_active") and not state_writable():
        emit_noop(is_agy)
        return
    flag = STATE_DIR / f"{prefix}-{session_id}.flag"
    draining = STATE_DIR / f"{prefix}-{session_id}.draining"
    dry = ".dry" if not notices else ""
    drain = STATE_DIR / f"{prefix}-{session_id}.drain{dry}"
    refire = STATE_DIR / f"{prefix}-{session_id}.refire{dry}"

    # Claim guard: a notice went out, no handoff ran, and the model says one is happening.
    guard = STATE_DIR / f"{prefix}-{session_id}.claimguard"
    if HANDOFF_CLAIM.search(last_text) and not guard.exists() and not banner and noticed_without_handoff(session_id):
        mark(guard, context)
        log(session_id, context, "claim-guard", "claimed a handoff that did not run", notices=notices)
        if notices:
            if is_agy:
                append_agy_chatlog(session_id, "auto-handoff", "claim-guard blocked premature handoff claim → resuming", STATE_DIR)
            emit_decision(is_agy, "AUTO-HANDOFF: No handoff ran. Correct it in one line and keep working.")
        else:
            emit_noop(is_agy)
        return

    if context < threshold:
        min_midturn = min(midturn_levels(is_agy=is_agy))
        to_unlink = [
            *((flag, draining) if (notices or is_agy) else ()),
            drain,
            refire,
            STATE_DIR / f"{prefix}-{session_id}.drain",
            STATE_DIR / f"{prefix}-{session_id}.drain.dry",
            STATE_DIR / f"{prefix}-{session_id}.refire",
            STATE_DIR / f"{prefix}-{session_id}.refire.dry",
            STATE_DIR / f"{prefix}-{session_id}.deltawait",
            STATE_DIR / f"{prefix}-{session_id}.bgwait",
        ]
        # Only reset midturn markers on a genuine drop below the lowest midturn level
        # (e.g. compaction); stops between 300k and 380k in AGY must not wipe .midturn.
        if context < min_midturn:
            to_unlink.extend((
                STATE_DIR / f"{prefix}-{session_id}.midturn",
                STATE_DIR / f"{prefix}-{session_id}.midturn.dry",
            ))
        for p in to_unlink:
            try:
                p.unlink()
            except OSError:
                pass
        emit_noop(is_agy)
        return

    pending = sorted(running)
    if flag.exists():
        if draining.exists() and not pending:
            draining.unlink(missing_ok=True)
            log(session_id, context, "relay-done", "last agent reported", notices=notices)
            if notices:
                if is_agy:
                    append_agy_chatlog(session_id, "auto-handoff", "last background agent reported → relaying to new tab", STATE_DIR)
                emit_decision(
                    is_agy,
                    "AUTO-HANDOFF: the last agent reported. Relay its result to the new tab "
                    "(SendMessage) and append it to the handoff file's \"Late results\" "
                    "section, then print 🟢 SAFE TO CLOSE THIS TAB and stop.",
                )
            else:
                emit_noop(is_agy)
            return
        try:
            last = max(int(p.read_text()) for p in (flag, refire) if p.exists())
        except Exception:
            last = context
            mark(refire, context)
        if context < last + REFIRE_STEP:
            emit_noop(is_agy)
            return
        mark(refire, context)
        log(session_id, context, "retired-reminder", f"grew {context - last} since the last fire", notices=notices)
        if notices and draining.exists():
            if is_agy:
                append_agy_chatlog(session_id, "auto-handoff", f"retired-tab relay reminder ({len(pending)} running)", STATE_DIR)
            emit_decision(
                is_agy,
                f"AUTO-HANDOFF: this session already handed off but {len(pending)} background "
                "agents it started are still running. Start nothing. Relay each report to the "
                "new tab (SendMessage) and append it to the handoff file's \"Late results\" "
                "section; after the last one reports, print 🟢 SAFE TO CLOSE THIS TAB and stop.",
            )
        elif notices:
            if is_agy:
                append_agy_chatlog(session_id, "auto-handoff", f"retired-tab reminder ({context // 1000}k tokens)", STATE_DIR)
            emit_decision(
                is_agy,
                f"AUTO-HANDOFF: this session already handed off and has since grown to {context} "
                "tokens. It is retired: do not start or continue work here. If the handoff tab "
                "is not running, run the handoff skill again; otherwise reply in one line that "
                "the work moved to the handoff tab, then stop.",
            )
        else:
            emit_noop(is_agy)
        return

    min_delta = min_work_delta(is_agy)
    delta_blocked, first_ctx, delta = compute_work_delta_blocked(context, min_delta, first_ctx, usage_count, is_handoff_boot)
    term_reason = data.get("terminationReason") or data.get("termination_reason") or ""
    budget_exceeded = bool(is_agy and term_reason == "MAX_TOKEN_BUDGET_EXCEEDED")

    if delta_blocked and context < hard_cap and not budget_exceeded:
        deltawait = STATE_DIR / f"{prefix}-{session_id}.deltawait"
        if not deltawait.exists():
            mark(deltawait, context)
            log(session_id, context, "delta-wait", f"work_delta={delta}<{min_delta}", notices=False)
        emit_noop(is_agy)
        return

    # AGY sets fullyIdle=False whenever IsDaemon=true dev servers are running.
    # When daemons are active, rely on transcript finite-task/subagent tracking (`pending`)
    # instead of letting long-running dev servers permanently deadlock auto-handoff.
    agy_not_idle = is_agy and (data.get("fullyIdle") is False) and not daemons
    dirty = dirty_tree(cwd)
    if (not budget_exceeded) and safe_point_blocked(context, hard_cap, pending, dirty, agy_not_idle):
        if drain.exists():
            emit_noop(is_agy)
            return
        bg_count = len(pending) + (1 if agy_not_idle and not pending else 0)
        why = f"background={bg_count} dirty_tree={dirty}"
        # In AGY, never wake an agent with decision="continue" while it is legitimately
        # yielding to wait for running background tasks/subagents (causes wasted turns +
        # premature feature-freeze deadlocks). Wait silently until background work finishes.
        if is_agy and bg_count > 0:
            bgwait = STATE_DIR / f"{prefix}-{session_id}.bgwait"
            if not bgwait.exists():
                mark(bgwait, context)
                log(session_id, context, "drain-notice", why, notices=False)
            emit_noop(True)
            return
        mark(drain, context)
        log(session_id, context, "drain-notice", why, notices=notices)
        if notices:
            if is_agy:
                append_agy_chatlog(session_id, "auto-handoff", f"pending ({context // 1000}k tokens, {why})", STATE_DIR)
                emit_decision(
                    True,
                    f"AUTO-HANDOFF pending: context is {context} tokens (threshold {threshold}) but "
                    f"uncommitted tracked changes ({why}) are holding back auto-handoff. "
                    "Continue finishing the current unit of work and commit or stash your changes "
                    f"before ending your turn so auto-handoff can run cleanly (hard cap {hard_cap} tokens). "
                    "Do not stop mid-feature waiting for a handoff while the tree is still dirty.",
                )
            else:
                emit_decision(
                    False,
                    f"AUTO-HANDOFF pending: context is {context} tokens (threshold {threshold}) but "
                    f"this is not a safe point yet ({why}). Do not start a new task and do not "
                    "launch new background agents or commands on your own. A newer owner instruction wins; "
                    "the handoff just waits until that work reports back. Finish the unit of work in "
                    "progress, let the running background work report back, commit, then end your turn; "
                    f"the handoff runs at the next clean stop, or regardless at {hard_cap} tokens. "
                    "If nothing is left to do right now, reply in one line and stop.",
                )
        else:
            emit_noop(is_agy)
        return

    mark(flag, context)
    n_running = len(pending) + (1 if agy_not_idle and not pending else 0)
    if n_running:
        mark(draining, context)
    (STATE_DIR / f"{prefix}-{session_id}.deltawait").unlink(missing_ok=True)
    (STATE_DIR / f"{prefix}-{session_id}.bgwait").unlink(missing_ok=True)
    handoff_why = "budget-exceeded" if budget_exceeded else ("hard-cap" if (context >= hard_cap or pending or agy_not_idle or dirty or delta_blocked) else "safe-point")
    log(session_id, context, "handoff", handoff_why, notices=notices)
    active_model = transcript_last_model(transcript, is_agy=is_agy)
    model_flag = f" --model {active_model}" if active_model else ""
    running_hint = f"--running {n_running}"
    running_note = (
        " That N is this hook's count; raise it if your own check in handoff skill step 3a "
        "finds more agents still running."
    )

    if is_agy:
        append_agy_chatlog(session_id, "auto-handoff", f"fired ({context // 1000}k tokens, {handoff_why}) → spawning new tab", STATE_DIR)
        model_guidance = (
            f"Keep --model {active_model} so the new tab inherits this session's model by default; only change --model if the user explicitly asked."
            if active_model
            else "herdr-handoff.sh inherits this session's current AGY model by default; pass --mode plan or --mode code for fallback routing."
        )
        reason = (
            f"AUTO-HANDOFF: this conversation's context reached ~{context} tokens "
            f"(threshold {threshold}). Do not continue the current task. "
            "Execute the handoff skill now: write "
            "/tmp/handoff-<YYYY-MM-DD-HHMMSS>-<slug>.md with the Write tool following the handoff skill "
            "template (MUST include Section 1 Main Context: Original User Objective, "
            "Governing Spec/Plan/Epic path, and Key User Decisions/Corrections so the "
            "new session does not lose the big picture), then run "
            f"{HANDOFF_SCRIPT} "
            f"\"<doc-path>\" --kind agy --mode <code|plan>{model_flag} --prompt \"auto-handoff: continue the work in "
            f"the new tab\" {running_hint} (absolute path).{running_note} Run herdr-handoff.sh as a single standalone command (no | tail, no 2>&1, no &&, no --no-yolo, no --allow-subdir). ({model_guidance}) Never reference raw transcript.jsonl paths in the handoff doc (summarize subagent findings in ## Late results). If running inside T3 Code with t3_thread_launch "
            "available, also call t3_thread_launch with the generated .prompt.txt content "
            "and workspaceStrategy=\"root\" (never spawn into a subfolder or .claude/worktrees/*). Report the handoff file path and Herdr/T3 "
            "target, then stop."
        )
    else:
        claude_model_guidance = (
            f"Keep --model {active_model} so the new tab inherits this session's model by default (still pass --mode code for implementation or --mode plan for specs/reviews/debugging)."
            if active_model
            else "Pick --mode code (starts Sonnet when no session model is set) when the Immediate Next Action is implementation: editing code, running/fixing tests, or executing tasks of an already-approved plan. Pick --mode plan (default model) for brainstorming, specs, plans, research, review/audit, or debugging with an unknown root cause; if unsure, pick plan."
        )
        reason = (
            f"AUTO-HANDOFF: this session's context reached {context} tokens "
            f"(threshold {threshold}). Do not continue the current task. "
            "Execute the handoff skill now: write "
            "/tmp/handoff-<YYYY-MM-DD-HHMMSS>-<slug>.md with the Write tool following the handoff skill "
            "template (MUST include Section 1 Main Context: Original User Objective, "
            "Governing Spec/Plan/Epic path, and Key User Decisions/Corrections so the "
            "new session does not lose the big picture), then run "
            f"{HANDOFF_SCRIPT} "
            f"\"<doc-path>\" --kind claude --mode <code|plan>{model_flag} --prompt \"auto-handoff: "
            f"continue the work in the new tab\" {running_hint}.{running_note} Run herdr-handoff.sh as a single standalone command (no | tail, no 2>&1, no &&, no --no-yolo, no --allow-subdir). {claude_model_guidance} "
            "Report the handoff file path, Herdr tab id, and chosen mode, then stop."
        )
    emit_decision(is_agy, reason)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # a Stop hook must never break the session it watches
