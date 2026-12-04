#!/usr/bin/env bash
# PreToolUse hook (Claude Code; also runs inside Claude Agent SDK threads in T3 Code): machine-wide agent budget.
# Matcher: Agent|Task|delegate_task|mcp__t3-code__t3_thread_launch
# Denies a new dispatch when (a) swap is nearly full, or (b) too many worker `claude` processes already run
# machine-wide, or (c) too many were spawned by T3 Code. Below the caps it adds the live counts as context.
# It also caps review fan-out: a reviewer-type Agent whose brief says `RISK: R2` is denied while another reviewer
# runs in this session (Rule 7: R2 gets ONE consolidated reviewer). Off switch: AGENT_R2_REVIEW_GUARD=off.
# A "worker" is a claude CLI whose parent is not an interactive shell/terminal (so your own tabs don't count).
# Env: AGENT_MAX_WORKERS (default 12), T3_MAX_THREADS (default 4), AGENT_SWAP_DENY (default 0.85 of swap total),
#      AGENT_SWAP_WARN (default 0.70; warns only when free memory is under AGENT_MEM_WARN_MIN, default 15),
#      AGENT_CONCURRENCY_GUARD=off to disable,
#      AGENT_GUARD_PS_CMD / AGENT_GUARD_SWAP_CMD / AGENT_GUARD_VMPRESSURE_CMD (tests: fake ps / sysctl).
#      AGENT_MEM_FREE_MIN (default 8), AGENT_VM_PRESSURE_DENY (default 4, Critical) + AGENT_VM_PRESSURE_FREE_MIN (10):
#      swap alone never denies; macOS keeps swap allocated after pressure ends, so deny only when
#      (swap >= DENY && free < 8%) OR (vm_pressure_level >= 4 && free < 10%). AGENT_GUARD_MEMFREE_CMD fakes free %.
set -u
[ "${AGENT_CONCURRENCY_GUARD:-on}" = "off" ] && exit 0
MAXW="${AGENT_MAX_WORKERS:-12}"; MAXT3="${T3_MAX_THREADS:-4}"; DENY="${AGENT_SWAP_DENY:-0.85}"; WARN="${AGENT_SWAP_WARN:-0.70}"
PS_CMD="${AGENT_GUARD_PS_CMD:-ps -Ao pid,ppid,command}"; SWAP_CMD="${AGENT_GUARD_SWAP_CMD:-sysctl -n vm.swapusage}"
INPUT="$(head -c 65536 2>/dev/null || true)"
TOOL="$(printf '%s' "$INPUT" | sed -nE 's/.*"tool_name"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' | head -1)"
case "$TOOL" in Agent|Task|delegate_task|mcp__t3-code__delegate_task|mcp__t3-code__t3_thread_launch) ;; *) exit 0 ;; esac
read -r WORKERS T3COUNT <<<"$($PS_CMD 2>/dev/null | awk '
  NR==1 && $1=="PID" {next}
  { pid=$1; ppid=$2; $1=""; $2=""; cmd=substr($0,3); cmds[pid]=cmd
    if (cmd ~ /(^|[ \/])claude( |$)/ && cmd !~ /concurrency-guard/) parent[pid]=ppid }
  END { w=0; t=0
    for (c in parent) { p=cmds[parent[c]]
      if (p ~ /T3 Code/) { t++; w++ }
      else if (p !~ /(^|\/|-)(zsh|bash|sh|fish|login|tmux|screen|Terminal|iTerm|ghostty|kitty|herdr|WarpTerminal)( |$|-)/) w++ }
    print w+0, t+0 }')"
# swap: "total = 10240.00M  used = 9108.94M ..." (or G units) (sysctl vm.swapusage); ratio used/total and MB used
read -r SWAPR SWAPUSED <<<"$($SWAP_CMD 2>/dev/null | awk '
  function to_mb(v,   n) { n=v; gsub(/[MGK]$/,"",n); if(v~/G$/) return n*1024; if(v~/K$/) return n/1024; return n+0 }
  { for(i=1;i<=NF;i++){ if($i=="total"){t=to_mb($(i+2))} if($i=="used"){u=to_mb($(i+2))} }
    r=(t>0)?u/t:0; printf "%.2f %d\n", r, u+0 }')"
: "${SWAPR:=0}" "${SWAPUSED:=0}"
deny(){ printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"%s"}}\n' "$1"; exit 0; }
# Rule 8: Opus thinkers run at effort medium unless the user named another effort in this task.
case "$TOOL" in delegate_task|mcp__t3-code__delegate_task)
  OPUS_EFFORT="$(printf '%s' "$INPUT" | jq -r 'select((.tool_input.target.model // "") | test("opus")) | (.tool_input.target.options | if type=="array" then (map(select(.id=="effort") | .value) | first) else .effort end) // empty' 2>/dev/null || true)"
  if [ -n "$OPUS_EFFORT" ] && [ "$OPUS_EFFORT" != "medium" ] && [ "${AGENT_OPUS_EFFORT_GUARD:-on}" != "off" ]; then
    deny "Rule 8: Opus 5.5 runs at effort medium (got ${OPUS_EFFORT}). Re-send with effort medium, or set AGENT_OPUS_EFFORT_GUARD=off if the user asked for ${OPUS_EFFORT}."
  fi ;;
esac
MEMFREE_CMD="${AGENT_GUARD_MEMFREE_CMD:-memory_pressure}"; MEMMIN="${AGENT_MEM_FREE_MIN:-8}"
VMPRES_CMD="${AGENT_GUARD_VMPRESSURE_CMD:-sysctl -n kern.memorystatus_vm_pressure_level}"
VMPRES_DENY="${AGENT_VM_PRESSURE_DENY:-4}"; VMPRES_FREE="${AGENT_VM_PRESSURE_FREE_MIN:-10}"
MEMFREE="$($MEMFREE_CMD 2>/dev/null | awk -F: '/free percentage/{gsub(/[ %]/,"",$2); print $2}')"; [ -n "$MEMFREE" ] || MEMFREE=0
VMPRES="$($VMPRES_CMD 2>/dev/null | tr -dc '0-9')"; [ -n "$VMPRES" ] || VMPRES=0
awk -v r="$SWAPR" -v d="$DENY" -v f="$MEMFREE" -v m="$MEMMIN" -v p="$VMPRES" -v pd="$VMPRES_DENY" -v pf="$VMPRES_FREE" \
  'BEGIN{exit !((r+0>=d+0 && f+0<m+0) || (p+0>=pd+0 && f+0<pf+0))}' && deny "Agent budget: swap is ${SWAPR} full, vm_pressure=${VMPRES} (deny at >=${VMPRES_DENY} with <${VMPRES_FREE}% free), and only ${MEMFREE}% memory free (min ${MEMMIN}%). The machine is under critical memory pressure; wait for running work to finish or close idle sessions before dispatching. Override: AGENT_MEM_FREE_MIN."
[ "$WORKERS" -ge "$MAXW" ] && deny "Agent budget: ${WORKERS} worker agents already run machine-wide (limit ${MAXW}, AGENT_MAX_WORKERS). Wait for one to finish with a single blocking wait, then dispatch."
case "$TOOL" in delegate_task|mcp__t3-code__delegate_task|mcp__t3-code__t3_thread_launch) [ "$T3COUNT" -ge "$MAXT3" ] && deny "T3 concurrency cap: ${T3COUNT} T3 Code agent threads already run (limit ${MAXT3}, T3_MAX_THREADS). Block once on t3_thread_wait, then launch." ;; esac
# subagents/*.meta.json gains "finished":true when an agent ends; a crashed agent never does, so a log idle for
# 30 min no longer counts. Reviewers fanned out in one message race the meta files, so a stamp of the last allowed reviewer
# catches them. A kernel flock (python3 fcntl) serializes the read and write: a mkdir lock let two reviewers through on
# the CI runner, and flock is released by the kernel if a holder dies. Only an allowed dispatch moves the stamp, so
# denied retries never extend the block. No python3: fail open.
review_cap(){
  [ "${AGENT_R2_REVIEW_GUARD:-on}" = "off" ] && return 0
  case "$TOOL" in Agent|Task) ;; *) return 0 ;; esac
  local re='reviewer|aios-(verifier|falsifier|silent-failures)' sub tp dir m stamp now label
  local msg="R2 review cap: another reviewer was dispatched in this session under a minute ago. Rule 7 gives R2 work ONE consolidated reviewer: merge the briefs into one agent. If the change is R1 or higher, label the briefs RISK: R1."
  sub="$(printf '%s' "$INPUT" | sed -nE 's/.*"subagent_type"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' | head -1)"
  printf '%s' "$sub" | grep -Eq "$re" || return 0
  # Only the brief's own first label counts: a brief may quote other labels, and "prompt" with these exact quotes is
  # the real key because quotes inside JSON strings are escaped.
  label="$(printf '%s' "$INPUT" | sed -E 's/.*"prompt"[[:space:]]*:[[:space:]]*"//' | grep -oE 'RISK:[[:space:]]*R[0-9]+' | head -1)"
  [ "${label##*[: ]}" = "R2" ] || return 0
  tp="$(printf '%s' "$INPUT" | sed -nE 's/.*"transcript_path"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' | head -1)"
  [ -n "$tp" ] || return 0
  dir="${tp%.jsonl}/subagents"; mkdir -p "$dir" 2>/dev/null || return 0
  for m in "$dir"/agent-*.meta.json; do
    [ -f "$m" ] || continue
    grep -q '"finished":true' "$m" && continue
    sed -nE 's/.*"agentType":"([^"]+)".*/\1/p' "$m" | grep -Eq "$re" || continue
    [ -n "$(find "${m%.meta.json}.jsonl" -mmin -30 2>/dev/null)" ] || continue
    deny "R2 review cap: reviewer '$(sed -nE 's/.*"description":"([^"\\]*).*/\1/p' "$m")' is still running. Rule 7 gives R2 work ONE consolidated reviewer: put this concern in that review or wait for it. If the change is R1 or higher, label the brief RISK: R1."
  done
  stamp="$dir/.r2-review-stamp"; now="${AGENT_GUARD_NOW:-$(date +%s)}"
  [ "$(STAMP="$stamp" NOW="$now" python3 -c '
import fcntl, os
p, now = os.environ["STAMP"], int(os.environ["NOW"])
with open(p + ".lock", "a") as lk:
    fcntl.flock(lk, fcntl.LOCK_EX)
    try:
        last = int(open(p).read().strip() or 0)
    except (OSError, ValueError):
        last = 0
    if now - last < 60:
        print("deny")
    else:
        with open(p, "w") as f:
            f.write(str(now))
' 2>/dev/null)" = "deny" ] && deny "$msg"
  return 0
}
review_cap
# Owner rule (2026-12-04): warn only when free RAM is strictly below 15% (default AGENT_MEM_WARN_MIN=15).
MEMWARN="${AGENT_MEM_WARN_MIN:-15}"
NOTE=""; awk -v f="$MEMFREE" -v m="$MEMWARN" 'BEGIN{exit !(f+0<m+0)}' && NOTE=" Swap is ${SWAPR} full with ${MEMFREE}% memory free (${SWAPUSED} MB swapped): keep this to one agent and no screenshots."
printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"Agent budget: %s/%s workers machine-wide, %s/%s T3 threads, swap %s full, %s%% memory free.%s Brief must carry the subagent budget."}}\n' "$WORKERS" "$MAXW" "$T3COUNT" "$MAXT3" "$SWAPR" "$MEMFREE" "$NOTE"
