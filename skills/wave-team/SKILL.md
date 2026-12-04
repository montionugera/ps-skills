---
name: wave-team
description: "Contract-first multi-domain wave orchestration with MECE file ownership, independent falsifier VETO gates, and persistent 3-strike circuit breaker. Auto-loads when a repo has .claude/team-org.json (or legacy docs/studio/agent-org.json) and the task spans parallel domains + integrator, 3D/visual multi-asset pipelines, or >=2 failed fix rounds. Supports init, run, and update modes across Claude Code, AGY, and Codex."
argument-hint: "[init | run | update] [task description]"
---

# Wave Team (`wave-team`)

Contract-first multi-agent orchestration for multi-domain, multi-asset, or multi-round work. Separates a thin non-coding orchestrator, disjoint parallel specialist lanes, a single integrator, and independent falsifiers with VETO authority.

## Org File Discovery & Precedence

1. Read `.claude/team-org.json` first.
2. Fall back to `docs/studio/agent-org.json` if `.claude/team-org.json` does not exist.
3. If both exist, use `.claude/team-org.json` and emit one warning.

---

## Mode 0 — Bypass & Precedence Gate

Before running any wave, check these bypass rules in order:

- **Linear numbered `plan.md`:** Hand off to `subagent-driven-development`.
- **Small coupled edits:** If the change is `<= bypass_threshold.max_lines` (default `250`) AND `<= bypass_threshold.max_files` (default `3`), AND is NOT a 3D/visual multi-asset pipeline, AND has NOT hit `>= 2` failed fix rounds, **bypass `wave-team` and execute inline** even when `.claude/team-org.json` exists.
- **Auto-`init` guard:** Run `init` ONLY when the user explicitly requests it or when starting a recurring multi-domain epic. Never auto-`init` on a one-off feature.

---

## Mode 1 — `init`

Bootstrap `.claude/team-org.json` for a repo:

1. Scan the repository layout, build/test commands, and `CLAUDE.md` / `AGENTS.md`.
2. Design **3–6 MECE roles** (hard cap: `<= 8` lanes):
   - **1 thin `orchestrator`** (`edits_code: false`).
   - **N `lanes[]`** with strictly disjoint `owns[]`, explicit `forbidden[]`, fast scoped `<10s` `verify_cmd`, and `model_tier` (`pro` | `standard` | `flash`).
   - **1 `integrator`** as the sole owner of shared entrypoints (`index.*`, `package.json`, `README.md`, router/wiring) and the full `build_cmd`.
   - **1–2 `falsifiers[]`** with `kind`, `gate_cmd`, `model_tier`, and `veto: true`.
3. Write `.claude/team-org.json` (`<= 120` lines, removing any `"unfilled": true` stub flag and ensuring `integrator.owns` covers `.claude/team-org.json`) and validate immediately:
   ```bash
   python3 ~/.claude/skills/wave-team/scripts/validate_org.py validate --repo-root . .claude/team-org.json
   ```
   Must exit `0` before proceeding (checks schema, disjoint globs, dead globs, and executable/script paths).
4. Run the **Level 2 Smoke Test** before finishing `init`:
   - Time each lane's `verify_cmd` and confirm it completes in `<10s`.
   - Negative `check-diff` check (out-of-bounds file must exit `2`):
     ```bash
     python3 ~/.claude/skills/wave-team/scripts/validate_org.py check-diff \
       --org .claude/team-org.json --lane <lane-id> --files README.md
     ```
   - Mode 3 `integrator` round-trip (`.claude/team-org.json` must exit `0`):
     ```bash
     python3 ~/.claude/skills/wave-team/scripts/validate_org.py check-diff \
       --org .claude/team-org.json --lane integrator --files .claude/team-org.json
     ```
5. Add `.claude/state/wave-ledger.json` (or `.claude/state/`) to `.gitignore` so wave state stays untracked.
6. Add a 2-line pointer in the repo's `CLAUDE.md` (if present). Do **not** duplicate role prose into hand-edited `.claude/agents/*.md` files.

---

## Mode 2 — `run` (Contract-First Wave Loop)

### Step 1: Validate Org & Load Ledger
- Run `validate_org.py validate --repo-root . .claude/team-org.json` (must exit `0`; rejects `"unfilled": true` stubs, dead globs, and missing scripts).
- Read `.claude/state/wave-ledger.json` if present (`wave_n`, `defect_fingerprints`, `strike_count`, `regressions`) and run `validate_org.py check-ledger .claude/state/wave-ledger.json`.

### Step 2: Contract Freeze
- Freeze shared types/interfaces, numeric acceptance metrics, and disjoint file ownership **before** spawning any lane.
- Wake only the lanes required for the current task.

### Step 3: Wave N (Parallel Lanes) & Git/Worktree Merge Contract
Choose the execution mode based on build needs:

- **Single-worktree mode (default inside a `psrw` feature worktree):**
  - Parallel lanes edit **only** files matching their `owns[]` globs.
  - Lanes run only read-only or scoped `<10s` checks (`verify_cmd`).
  - Lanes **NEVER** run `git add`, `git commit`, or shared full builds (prevents `git index.lock` and build-cache races).
  - `integrator` runs the full build and commits once in Wave Nb.
- **Isolated-branch mode (when lanes require independent builds):**
  - Spawn each lane in an isolated worktree: `Workspace: "share"` (AGY) or `isolation: "worktree"` (Claude Code).
  - `integrator` merges lane branches sequentially before Wave Nb.

**Post-lane diff gate (mandatory after every lane):**
```bash
python3 ~/.claude/skills/wave-team/scripts/validate_org.py check-diff \
  --org <org-file> --lane <lane-id> --base <base-sha>
```
Use `--base <base-sha>` in isolated-branch mode (checks tracked diffs plus untracked files), or pass `--files f1 f2 ...` for per-lane file lists in a shared worktree. `<org-file>` defaults to `.claude/team-org.json` (fallback `docs/studio/agent-org.json`). Exit `2` indicates an out-of-bounds or forbidden file edit — revert or reassign before integration.

### Step 4: Wave Nb (Integration)
- `integrator` wires shared entrypoints, runs `build_cmd`, and produces a clean diff and/or rendered visual artifacts.

### Step 5: Independent Falsifier VETO Loop
- **Input lock:** Pass the falsifier **ONLY** `{full parent acceptance criteria, git diff / rendered artifacts, gate_cmd}`. **NEVER** pass builder self-reports, narrowed sub-slice diffs, or "approved/exempted" priming notes.
- **Model independence:** The falsifier MUST run on a frontier model distinct from the builder's (on Claude, a `fable` falsifier over an `opus` builder counts as distinct). Pair with `aios-review-chain` for code changes and `vision_qa` / `codex_qa` for visual, 3D, or UI work.
- **Persistent 3-Strike Circuit Breaker:**
  - Record each defect fingerprint in `.claude/state/wave-ledger.json` (`wave_n`, `defect_fingerprints`, `strike_count`, `regressions`).
  - Run `validate_org.py check-ledger .claude/state/wave-ledger.json`.
  - **Hard-stop** and escalate or switch upstream approach when `strike_count >= 3` for any defect class OR fixing A breaks B twice (`regressions >= 2`).
  - This is global rule 6's trial-and-error breaker, counted per defect class across waves. It is not a fix-round allowance: inside one wave, a code review still gets ONE fix round and ONE scoped re-review, plus a second round only for a still-open Critical or Important finding (`subagent-driven-development`).

---

## Mode 3 — `update` (Event-Driven Maintenance)

Update `.claude/team-org.json` in the **same commit as the fix** ONLY when one of these triggers occurs:
1. A file-overlap conflict between lanes or with the integrator.
2. A recurring falsifier finding (`>= 2x`).
3. A new repository domain is added.

Re-run `validate_org.py validate --repo-root . .claude/team-org.json` (must exit `0`).

---

## Tri-Harness Dispatch & `model_tier` Mapping

Build each lane's inline brief directly from `.claude/team-org.json` (do not rely on static per-lane agent files).

| Harness | Dispatch Mechanism | `pro` | `standard` | `flash` |
|---|---|---|---|---|
| **Claude Code** (primary) | `Agent` with inline brief from lane JSON (do not expect native `subagent_type:<lane-id>`) | `opus` (`claude-opus-5-5`) for build lanes, incl. 3D/visual; `fable` (`claude-fable-5-2`, `medium+`) for planner / spec / falsifier roles | `sonnet` (`claude-sonnet-5-5`) | `haiku` |
| **AGY (Gemini)** (overflow only) | `invoke_subagent` with inline brief from lane JSON (**NEVER** `/teamwork`) | `Model: "pro"` (`gemini-4-neon`) | `Model: "pro"` or `Model: "flash"` (fit-to-task) | `Model: "flash"` |
| **Codex** | Fresh subagent / worker with inline brief from lane JSON | `gpt-6.1-terra` (high) / frontier review | `gpt-6.1-terra` (medium) | fast tier |

**Claude-first routing (JOYMIFY_POLICY.md §2, global Rule #8):**
- **Planner + spec builder + falsifier:** `fable` (`claude-fable-5-2`, effort `medium+`) is allowed and preferred when the task needs frontier planning, spec work or adversarial verification.
- **3D / modeling / visual lanes:** `opus` (`claude-opus-5-5`) minimum, or `fable` `medium+`; never below `opus` on Claude.
- **General coding:** `opus` / `sonnet`. **Lookups / mechanical:** `haiku`.
- **AGY:** overflow only (Claude quota tight or explicitly requested).

**Standing prohibitions:**
- **NEVER** use `/teamwork` for wave lanes.
- **NEVER** use `xhigh` effort for wave lanes.

---

## `.claude/team-org.json` Schema

```json
{
  "version": 1,
  "repo": "example-repo",
  "archetype": "game-3d | web-app | backend-svc | multi-package",
  "bypass_threshold": { "max_lines": 250, "max_files": 3 },
  "orchestrator": { "role": "chief_of_staff", "edits_code": false },
  "lanes": [
    {
      "id": "lane-1",
      "role": "Domain Specialist",
      "owns": ["src/domain_a/**"],
      "forbidden": ["src/index.ts", "package.json", "README.md"],
      "verify_cmd": "pytest tests/domain_a -q",
      "model_tier": "standard"
    }
  ],
  "integrator": {
    "role": "Integrator",
    "owns": ["src/index.ts", "package.json", "README.md", ".claude/team-org.json"],
    "build_cmd": "pnpm build"
  },
  "falsifiers": [
    {
      "id": "code-falsifier",
      "kind": "aios-review-chain | script | visual-qa",
      "gate_cmd": "python3 scripts/falsifier_gate.py",
      "model_tier": "pro",
      "veto": true
    }
  ],
  "known_traps": []
}
```
