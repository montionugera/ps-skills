# ps-skills

Personal [Claude Code](https://claude.com/claude-code) skills (`ps-*`) — distributable, tested, install with one command.

[![CI](https://github.com/montionugera/ps-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/montionugera/ps-skills/actions/workflows/ci.yml)

## What's inside

| Skill | What it does |
|-------|--------------|
| **ps-commu-explain** | Turns "explain X" into a fact-checked, visually rich web explanation (diagrams, animation, interactivity) served from `/tmp` and handed back as a verified localhost URL (or tailnet-only HTTPS via `serve.sh <slug> --tailnet`, overridable via `TAILSCALE_BIN`). Six-stage chain — brief (`Lang: en\|th`) → facts → storyboard → author → verify (render gate + reader gate) → handoff — gated by `scripts/lint.sh` and `scripts/verify.sh`. Mechanical steps are scripted so the model only does the judgment: `skeleton.sh` drafts `content.md` from the storyboard, `verify.sh` does one Chrome load per cycle and `verify.sh --reader-prompt` builds the reader-gate prompt, `handoff.sh` prints the handoff, and init, serve, skeleton, verify and handoff log to the workspace's `timings.log`. Self-contained with offline vendored assets, shared design tokens, declarative `.tabs`/`.accordion`, and HTML and React+TS templates. |
| **ps-interactive-learning-builder** | Orchestrates research, learning design, interactive builds, independent audits, and durable verification for traceable courses and explorable references. |
| **ps-release-workflow-init** | Opt a repo into the ship-the-release workflow (`.release.json`, backlogs, routing convention). |
| **ps-release-workflow-idea** | Capture a new idea (`I-NNN`) in the idea backlog. |
| **ps-release-workflow-refine** | Promote a solid, approved idea into the refined backlog (`F-NNN`). |
| **ps-release-workflow-claim** | Claim a refined feature and cut an isolated per-feature worktree. |
| **ps-release-workflow-ship** | Merge a finished feature into the in-progress release (Gate 1). |
| **ps-release-workflow-sync-main** | Absorb commits from `main` (squash-merged hotfixes) into the in-progress release on demand (Gate 1). |
| **ps-release-workflow-new-release** | Open a new release cycle and its `_release` worktree. |
| **ps-release-workflow-promote** | Squash-merge a full release to main and deploy (Gate 2; fails on any `[gate-skip]` line). Nightly full gates for the Atlas repos: see [lifecycle.md](engine/ps-release-workflow/docs/lifecycle.md). |
| **ps-release-workflow-guard** | The PreToolUse guard that blocks edits on `main` / foreign worktrees. |
| **ps-release-workflow-cleanup-legacy** | Housekeeping for marker-less legacy worktrees. |
| **ps-release-workflow-full-promote** | Whole release turnover in one shot: promote, babysit CI, merge, watch deploy, clean up, open the next release. |
| **ps-release-workflow-hotfix** | Cut the sibling worktree for an urgent fix straight to `main`, bypassing the release branch. |
| **ps-release-workflow-status** | Read-only one-screen report of the release, features, claims, and what to do next. |
| **ps-release-workflow-unclaim** | Abandon a claimed feature: remove its worktree and clear the claim (keeps the branch). |
| **handoff** | Continue permitted work in the same turn after claiming a handoff. Compact the session into an action-first handoff doc (with first-batch cold-start discipline and `transcript.jsonl` lint) and spawn a fresh agent tab in Herdr or T3 Code at the trusted repo root (never subfolders/worktrees); ships auto-handoff and context-bloat hooks (`hooks/auto-handoff-stop.py`, `hooks/auto-handoff-midturn.py`, `hooks/agy-read-bloat-guard.py`, `hooks/handoff-bash-guard.py`). `herdr-handoff.sh` refuses a doc over 10240 B (`HERDR_HANDOFF_MAX_BYTES`) unless `--force`, and pastes the session core note through `scripts/compact_core_note.py` (2500 B, `HERDR_HANDOFF_CORE_NOTE_MAX_BYTES`; Goal top, newest Key and open Checklist lines). |
| **agy-worker** | Two-mode execution: (1) native in-session AGY multi-agent orchestration (`invoke_subagent`, `define_subagent`, `send_message`, `Workspace: "share"|"branch"`) with 80/20 Flash (`gemini-3.8-flash-high`) vs Frontier Neon (`gemini-4-neon`) tiering; (2) external CLI dispatch via `dispatch-worker --agent agy` with quota guarding and verify gates. Binaries: `dispatch-agy-worker`, `dispatch-cursor-worker`, `dispatch-worker`. |
| **url-state-resilience** | Enforces URL-as-State, deep-linking, and reload resilience across web dashboards and SPAs; provides `check-url-state.sh` linter and `url-state-guard.py` hook for non-regression. |
| **macos-audio-hud** | Engineering standards for macOS native floating HUDs and real-time CoreAudio/AVFoundation voice companion clients (`AUVoiceProcessing`, channel 0 extraction, dynamic converters, NSRecursiveLock, floating `NSPanel`, Carbon hotkeys). |
| **rokid-glasses-companion** | Engineering standards and hardware trap mitigations for Rokid AI Smart Glasses and Android AR wearables (direct Wi-Fi WebSocket architecture, `AudioSource.MIC` + AGC/limiter, walkie-talkie echo suppression, raw key debouncing, priority 999 `KeyReceiver`). |
| **multimodal-voice-companion** | Universal protocol standards and audio contracts for real-time live voice/vision companions (WebSocket `/ws/live`, 16 kHz up / 24 kHz down linear PCM, mandatory barge-in buffer flush contracts, dual-ended RMS dBFS telemetry, reconnect resilience). |
| **agentic-vault** | Deterministic Second Brain operating system managing knowledge across 4 Big Phases and 3 Core Categories with Go static gateway (`vault-engine`), append-only capture ledger, optimistic concurrency control (OCC), and human review queues. |
| **spec-review** | Multi-lens spec review (tech / QA / product / UX checklist lenses in parallel, citation-verified merge, Heavy audit) before an R0 approval gate; Step 6 logs counts to `sdd-spec-reviews.jsonl` via `record-sdd-spec-review` when installed. |
| **wave-team** | Contract-first multi-domain wave orchestration (`init` / `run` / `update`) with MECE file ownership, Bypass Gate, Git/Worktree Merge Contract, independent falsifier VETO loop, persistent `.claude/state/wave-ledger.json` 3-strike circuit breaker, and stdlib `scripts/validate_org.py` (`validate`, `check-diff`, `check-ledger`) across Claude Code, AGY, and Codex. |

The `ps-release-workflow-*` skills are thin wrappers over a shared Python engine
([`engine/ps-release-workflow`](engine/ps-release-workflow)) — they call its scripts at runtime, so the
engine is installed alongside them.

## Layout

```
ps-skills/
├── skills/                     # the ps-* skills (copied into ~/.claude/skills)
│   ├── ps-commu-explain/
│   ├── ps-interactive-learning-builder/
│   └── ps-release-workflow-*/
├── engine/
│   └── ps-release-workflow/    # Python engine for the release-workflow skills
│                               # (→ ~/.claude/ps-release-workflow)
├── install.sh
└── .github/workflows/ci.yml
```

## Install

Requires a [Claude Code](https://claude.com/claude-code), Codex, or [Google Antigravity](https://github.com/google-gemini) setup.

```bash
git clone https://github.com/montionugera/ps-skills.git
cd ps-skills
./install.sh           # symlink skills into ~/.claude, ~/.codex, ~/.gemini/config, and ~/.cursor
# or
./install.sh --parity  # reconcile full parity: mirror Claude skills into Gemini & archive junk
# or
./install.sh --copy    # copy a snapshot instead of symlinking
```

Then restart your agent session so the new skills are discovered.

- `ps-commu-explain` is self-contained and works immediately.
- `ps-release-workflow-*` use the engine installed at `~/.claude/ps-release-workflow`.
- `dispatch-worker` / `dispatch-agy-worker` / `dispatch-cursor-worker` are linked into `~/.local/bin/`. (`dispatch-codex-worker` is still linked, and only prints the "codex is disabled" refusal.)
- `ps-plugin-bridge` is linked into `~/.local/bin/` to bridge Claude plugins to Antigravity CLI.
- `ps-work` is linked into `~/.local/bin/`: `ps-work link` records a vault project's repo + feature ID, and `ps-work show` prints the project goal beside the live `psrw status --json` feature status (read-only; never writes release state into the vault).

Running `./install.sh` in an interactive terminal automatically prompts you to choose your default routing chain and on-demand preferences, writing to `~/.config/dispatch/config.env`.

Live tools, skills, and hooks are linked **only by `install.sh` from the main checkout** — never `ln -s` into a `.claude/worktrees/` path (worktrees are deleted on promote/cleanup). Even if invoked from a worktree, `install.sh` resolves `REPO` to the main checkout, re-points any managed link that is dangling or points into `.claude/worktrees/`, and leaves unrelated foreign symlinks untouched. On macOS, `install.sh` also runs `bin/install-schedule.sh` when `~/Library/LaunchAgents/local.vault-distill.plist` is missing, fails `plutil -lint`, or lacks `Label`/`ProgramArguments`.

Install into a non-default Claude home with `CLAUDE_HOME=/path ./install.sh`.

## Native AGY Multi-Agent & External Worker Fan-out (`dispatch-worker`)

The toolkit provides two complementary multi-agent execution modes:

### Mode 1: In-Session Native AGY Orchestration (Inside Antigravity)

When running inside Google Antigravity (`agy`), orchestrators use native subagent primitives directly without shelling out:
- **`invoke_subagent`**: Concurrently launch subagents in isolated workspaces:
  - `Workspace: "share"`: Shared git worktree for parallel disjoint tasks (zero clone overhead).
  - `Workspace: "branch"`: Isolated branched worktree for overlapping or high-blast-radius edits.
  - `Workspace: "inherit"`: Shares current working directory for read-only research and inspections.
- **`send_message`**: Multi-turn warm fix loops to resume idle implementers without cold-start penalties.
- **`define_subagent`**: Define custom session-scoped roles (e.g. `code-reviewer`, `self-grill-auditor`).
- **`manage_subagents`**: Supervise, list, and terminate active subagents.

#### 80/20 Flash-First Tiering:
- **80% Fast Worker Tier (`Model: "flash"` / `gemini-3.8-flash-high`)**: Fast exploration (`graft`), `.drawio` XML authoring, HTML rendering, plan implementers and their one fix round, test verification (`Verify`), and simplification (`/simplify`).
- **20% Frontier Tier (`Model: "inherit"` / `gemini-4-neon`)**: Thin orchestrator thinking/planning, Step 3 adversarial review (`code-reviewer`), and the second (last) fix round on a still-open Critical/Important finding.

### Mode 2: External CLI Dispatch (`dispatch-worker`)

Offload token-heavy code editing and test cycles from Claude Code or headless scripts to external coding CLIs (**Antigravity CLI** or **Cursor CLI `cursor-agent`**) with quota/on-demand guarding and automated fallback to Claude internal subagents.

**Codex is disabled (2026-10-03).** The dispatcher never routes to OpenAI Codex, in any mode: `--agent codex` exits 2 with `codex is disabled`, a `--priority` chain entry naming codex is dropped with a one-line notice on stderr (a chain naming only codex exits 2), and `--agent auto` considers agy alone. The single switch is `DISABLED_AGENTS` at the top of `bin/dispatch-agy-worker`.


```bash
# Check quota and authentication status across providers
dispatch-worker --agent auto --check-quota
dispatch-cursor-worker --check-quota

# Priority chain routing (Cost-efficient Cursor On-Demand -> AGY)
dispatch-worker --priority "cursor:gemini-3.8-flash > agy" --allow-on-demand --task "Write unit test and implement feature"

# Run in an isolated temporary git worktree (default worker: gemini-3.8-flash-high)
dispatch-worker --agent agy --isolated --task "Refactor module X"

# Escalate to the frontier AGY model for a complex task, or for the second (last) fix round on an open Critical/Important finding
dispatch-worker --agent agy --escalate --isolated --task "Fix complex concurrency race"
```

Configure default preferences in `~/.config/dispatch/config.env` or via environment variables:
```bash
# Mode: "subscription_quota_remaining" (strict flat rate, $0 extra) or "on_demand" (metered pay-as-you-go)
export AI_AGENT_AUTO_DISPATCH_SKILL_DISPATCH_MODE="subscription_quota_remaining"
export AI_AGENT_AUTO_DISPATCH_SKILL_DISPATCH_ROUTING_PREFERENCE="cursor:gemini-3.8-flash > agy"
```

### Thinking tasks (`dispatch-thinker`)

`dispatch-thinker` (= `dispatch-worker --capability deep-design-v1`; `--think` uses the same routing) sends deep-reasoning work to **Frontier Tier models: Claude Opus 5.5 or Gemini 4 Neon (`gemini-4-neon-high`)**. Reasoning effort defaults to **`medium`** (`--effort` on CLI overrides). Claude runs least-privilege (read tools + Write/Edit only; no Bash or web). `dispatch-thinker` exits `12` (fail closed) when neither frontier thinker is available or an unsupported model is requested. `--agent claude` or `--agent agy` pins the provider.

| Env var | Default | Purpose |
| :--- | :--- | :--- |
| `CLAUDE_THINK_MODEL` | `claude-opus-5-5` | Claude thinker model id |
| `AGY_THINK_MODEL` | `gemini-4-neon-high` | AGY thinker model id |
| `THINK_EFFORT` | `medium` | Default reasoning effort for thinking tasks (`--effort` overrides) |
| `CLAUDE_THINK_EFFORT` | unset | Claude-specific thinker effort override |
| `AGY_THINK_EFFORT` | unset | AGY-specific thinker effort override |
| `DISPATCH_THINKER_SKIP_CLAUDE` | unset | `1` marks Claude unavailable |

## Ratchet: a rejected file becomes a permanent test (`ratchet`)

A project opts in with a `.ratchet.json` at its root that names, per kind of artifact, the project's own check command and the files that make up that gate. State lives in plain files under the project's ledger folder.

```bash
ratchet verdict <artifact> rejected --quote "<the owner's words>"   # freezes the file and its input as a case
ratchet calibrate        # every case must still fail today's gate; a case that now passes is a regression
ratchet gate <artifact>  # exit 0 allow, exit 2 deny (check fails, regression, rejected file, round cap, undeclared input change)
ratchet switch <slug> --what "<what changed upstream>"   # once per slug, after the round cap
ratchet status           # at most 10 lines
```

A pass is valid only for one artifact, one gate and one input file, so changing the gate makes every older pass stale. A crashed check is never stored. `gate` fails closed. Without `.ratchet.json` every command exits 0 and prints nothing. A check must depend only on the artifact, its input file and the gate files, and the project path must not contain spaces. `.ratchet.json` is part of every gate: treat an edit to it like an edit to a gate file. `gate` and `verdict` find the project from the artifact's folder; a door should run them with the project root as the working folder. A project's `.ratchet.json` must be the only one at or above its artifacts, and an artifact must not be a symlink out of the project; `gate` denies both. Tests: `python3 -m pytest tests/test_ratchet.py -q`.

## Self-hosted CI runners (`gh-repo-runner`)

One Linux runner container per private repo on the Mac's OrbStack Docker host, so CI stops burning billed Actions minutes. Refuses public repos. The registration token goes from `gh` into the container without being printed.

```bash
gh-repo-runner montionugera/<repo> start|status|logs|stop
gh-repo-runner montionugera/<repo> use-hosted        # fallback: CI_RUNNER='["ubuntu-24.04"]' (billed)
gh-repo-runner montionugera/<repo> use-self-hosted
```

Which jobs may run self-hosted, the minimum branch protection on prod repos, and the `--admin` budget fallback: [`docs/ci-runners-and-branch-protection.md`](docs/ci-runners-and-branch-protection.md). Tests: `python3 -m unittest tests.test_gh_repo_runner -v`.

## Plugin Bridge & Antigravity (agy) Context Budget (`ps-plugin-bridge`)

Bridge Claude plugins (e.g. `superpowers`, `frontend-design`) directly into Google Antigravity CLI (`~/.gemini/config/plugins`):

```bash
ps-plugin-bridge --sync   # bridge enabled Claude plugins and prune disabled ones (protects agy context budget)
ps-plugin-bridge --list   # inspect bridged plugins, skill counts, and context budget status
ps-skills-doctor --fix    # audit runtime health, repair broken symlinks, and link agy binaries
```

### One source of rules for agy & Codex (`sync-agent-rules`)

`~/.gemini/GEMINI.md` and `~/.codex/AGENTS.md` are build outputs of `~/.claude/CLAUDE.md`, never hand copies. `@file` import lines such as `@RTK.md` are resolved inline; target-only rules live in `<target-dir>/GEMINI.local.md` (AGY) or `<target-dir>/AGENTS.local.md` (Codex).

- **Target isolation (`--profile {auto,agy,codex,claude}`):** inferred automatically from `--target` (`AGENTS.md`/`.codex` -> `codex`, `GEMINI.md` -> `agy`). `AGY_TOOL_MAPPING_BANNER` is emitted for `agy` only. `<!-- TARGET:claude,agy -->...<!-- /TARGET -->` blocks and Codex-incompatible async-turn directives (`end the turn immediately`, `dispatch-worker, background`) are stripped for `codex`.
- **Codex turn-ending & size guard:** `# Codex turn-ending` from `AGENTS.local.md` is hoisted to the top of generated `AGENTS.md` (no duplicate in tail), and Codex output is checked against `project_doc_max_bytes = 65536` (`--max-bytes`).

```bash
bin/sync-agent-rules --check                                   # check ~/.gemini/GEMINI.md (default agy profile)
bin/sync-agent-rules --write                                   # back up and regenerate GEMINI.md
bin/sync-agent-rules --check --target ~/.codex/AGENTS.md       # check Codex AGENTS.md (codex profile auto-inferred)
bin/sync-agent-rules --write --target ~/.codex/AGENTS.md       # back up and regenerate Codex AGENTS.md
```

### Codex Stop Turn Gate & Turn Health Rollup (`turn-gate-rollup`)

- **`scripts/turn_gate/codex_stop_turn_gate.py`**: Codex `Stop` hook (strictly `log_only` by default via `CODEX_TURN_GATE_MODE=log_only`; fails open on adapter errors; never emits `continue: false`; preserves AIOS `codex_local_stop.py` and `config.toml` trust slots when appended at the end of `hooks.Stop`). Inspects only open, non-archived child threads belonging to the active session in `~/.codex/state_5.sqlite` and logs zero raw message text to `~/.local/state/turn-gate-events.jsonl` (`TURN_GATE_EVENTS_PATH`).
- **`scripts/turn_gate/claude_stop_announce_gate.py`**: Claude `Stop` announce gate sharing `scripts/turn_gate/core.py` (fixes `"optional"` false positives) and emitting the same zero-raw-text JSONL schema.
- **`bin/turn-gate-rollup`**: Deterministic JSON/summary aggregator for OpenBot Dashboard Page (`openbot.dashboard_page`), deduplicating on `(provider, session_id, turn_id, hook_pass)` and displaying `N/A` whenever a turn-level or compaction source is unproven.

```bash
bin/turn-gate-rollup --format json      # OpenBot Dashboard Page Turn Health JSON contract
bin/turn-gate-rollup --format summary   # human-readable Turn Health table + pre-enforce gate status
```

### Why Antigravity (agy) Can Struggle to Detect Skills

Antigravity CLI indexes all skills from `~/.gemini/config/skills/` and all sub-plugins in `~/.gemini/config/plugins/*/skills/`. However, Antigravity enforces a **strict context budget** for skills in its prompt:
- If total discovered skills exceed ~80–100, Antigravity **alphabetically truncates** the skill list.
- Because `ps-*` and `subagent-*` start late in the alphabet, mega-plugins (such as `ecc` with 270+ skills) cause `ps-release-workflow-*` and personal skills to be silently excluded from Antigravity sessions.
- `ps-plugin-bridge --sync` automatically reads `~/.claude/settings.json`'s `enabledPlugins` and **prunes disabled plugins** from Antigravity so your skill roster remains compact, healthy, and fully visible to agy.


## Keeping in sync

After `./install.sh`, everything in `~/.claude` is a symlink into this clone, so there is one copy.

```bash
ps-skills-sync            # pull (fast-forward only) + link newly added skills + status
ps-skills-sync --push     # publish local edits: secret scan -> branch -> PR -> CI -> squash-merge
ps-skills-sync --scan     # just the secret scan
```

Automatic pull on session start (throttled to once per 6h, silent when up to date) — add to
`~/.claude/settings.json` under `hooks.SessionStart`:

```json
{ "matcher": "", "hooks": [{ "type": "command", "command": "~/.local/bin/ps-skills-sync --hook", "timeout": 20 }] }
```

It never pushes on its own (this repo is public) and never pulls over uncommitted edits — it prints a
one-line reminder instead. The `handoff` skill's Stop hook (`skills/handoff/hooks/auto-handoff-stop.py`,
linked to `~/.claude/hooks/`) is registered the same way; see that skill's `SKILL.md`.

## Using the skills

- **ps-commu-explain** — say *"explain X"* / *"show me how X works"*, or invoke `/ps-commu-explain <topic>`.
  `init.sh <slug>` scaffolds a workspace with `00-brief.md` (3 reader questions + section budget),
  `01-facts.md` (`F<n> | statement | source` rows), and `02-storyboard.md` (section → question → facts) —
  sibling to `app/`, never served. `scripts/lint.sh` gates all four authoring files (brief placeholders,
  fact citations, storyboard coverage, `app/content.md`'s component rules); `serve.sh` runs it
  automatically and refuses to serve on failure. `scripts/skeleton.sh <slug>` drafts `app/content.md`
  (one `TODO(` line per storyboard row; lint rejects any left). `scripts/verify.sh` is the render gate
  (headless Chrome asserts, one load that also writes `page-text.txt`); `verify.sh <slug> --reader-prompt`
  prints the prompt for a Sonnet reader-gate subagent, which reads only that page text and must answer the
  brief's 3 questions with citations. `scripts/handoff.sh <slug>` prints the final handoff. Authors read
  `app/components-index.md` (a 25-line index) before grepping `components.md`.
  Modes: `/ps-commu-explain list`, `/ps-commu-explain clean`.
  Built explanations live under `/tmp/ps-commu/<slug>/` and self-destruct after 24h; `serve.sh <slug> --tailnet`
  publishes tailnet-only HTTPS on port `177xx` (`TAILSCALE_BIN` overrides the `tailscale` CLI).
- **ps-interactive-learning-builder** — invoke `/ps-interactive-learning-builder <topic>` to create a
  source-backed course, explorable reference, or hybrid learning project with gated audit and verification.
- **ps-release-workflow** — start with `ps-release-workflow-init` in a repo, then
  idea → refine → claim → ship → promote. Hotfixes merged to `main` are merged into
  `release/<v>` automatically by `psrw ship` and `psrw promote` before they gate or deploy
  (a conflict refuses with the exact command, and `promote --babysit` refuses to merge if
  `main` advanced while CI ran); `psrw sync-main` does it on demand (`--strict` refuses
  when `origin/main` cannot be fetched), `psrw sync` pulls `release/<v>` into an in-flight
  feature worktree, and `psrw status` flags a release that is behind `main`. Emergency
  bypasses: `--no-sync-main` (ship) and `--allow-stale-main` (promote). Ship and promote also
  refuse a detached/wrong-branch worktree and an empty or bookkeeping-only diff
  (`--allow-backlog-only` to override). Each skill's
  `SKILL.md` documents its preconditions.

### Automatic knowledge retrieval (I-039 slice 1)

- `vault-engine context --cwd <dir>` / `--query "<prompt>"`: print the vault notes relevant to a session, from the index only, no LLM.
- `skills/agentic-vault/hooks/vault-recall.py`: UserPromptSubmit hook. Injects up to 2 notes (1,200 bytes) per prompt, skips prompts that start with `<`, each note once per session, at most 6 notes and 2,400 bytes per session. Register it once in `~/.claude/settings.json` under `hooks.UserPromptSubmit`: `{"type": "command", "command": "python3 ~/.claude/hooks/vault-recall.py", "timeout": 5}`.
- `tools/vault-engine/recall_eval.sh <set.jsonl> [min]` and `precision_eval.sh <set.jsonl> [min_percent]`: score retrieval recall and precision against private labelled prompt sets.
- Visibility: the first prompt of a session appends `{ts, session_id, ok: true}` to `heartbeat.jsonl` when the engine answers, or `{ts, session_id, kind, detail}` (`kind` is `exit`, `timeout`, `missing` or `exception`) to `errors.jsonl` in the state directory and injects one line saying recall is down. Nothing more is written for that session. `install.sh` builds `vault-engine` to a temp path and installs it only if `context --cwd` exits 0; otherwise it prints the reason and keeps the installed binary. `ps-skills-doctor` accepts the launchd job `local.vault-distill` as well as a crontab line.
- Env: `VAULT_RECALL=0` turns the hook off; `VAULT_ENGINE` and `VAULT_RECALL_STATE` override the binary and the state directory. It is also off when `VAULT_CONTEXT_BOOTSTRAP=0` or `CLAUDE_VAULT_SUMMARY=0` (dispatch workers).
- `ps-skills-doctor` reports when the hook is missing or unregistered, or the index lacks retrieval fields.

### Automatic knowledge save, shadow mode (I-039 slice 2)

- `vault-distill` (nightly, cron `40 23 * * * PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin VAULT_DISTILL_SKIP_REPOS= $HOME/.local/bin/vault-distill >> $HOME/.claude/logs/vault-distill.log 2>&1`): rotates `_inbox/agent/session-summaries.md`, builds a digest of at most 12,000 bytes per finished session (user prompts and the last assistant text of each turn, no tool output, plus a signals line), and asks Jev `jev-gate classify-lesson` whether it holds a lesson. At most 20 sessions a night go to one `gemini-3.8-flash` Gemini API call that writes a draft note. The extractor is a direct Gemini API call (plain HTTP, no tools); the key is `GEMINI_API_KEY` from the environment, else the macOS Keychain entry `joy-companion` / `gemini`, and it travels only in a request header. A failed call is named in the report (`<stage> failed: <reason>`); a session whose extract call fails on the tool side stays `extract-pending` (invalid at the third failure), and two failures in a row end extraction for the night. The report counts `extract_tokens`, the tokens the night's extract calls used. A draft must quote evidence from the digest and pass `jev-gate score-draft` to become a candidate; a candidate that is the same lesson as one from another session (`jev-gate same-lesson`) merges into it. Review: every `candidate` or `would-publish` draft not reviewed in the last 7 days, oldest first, at most `VAULT_DISTILL_REVIEW_MAX` (10) a night, gets one `claude -p --model claude-opus-5-5` call run from an empty temp directory with `--safe-mode` (no user hooks, CLAUDE.md, skills or plugins loaded; `CLAUDE_VAULT_SUMMARY=0`), `--permission-mode dontAsk`, `--strict-mcp-config`, `--no-session-persistence`, and `--tools Read,Grep,Glob` with `--allowedTools` scoped only to the draft file, digest file, `04_Knowledge/**`, the session repos, `~/.claude/skills/**`, and `~/.claude/CLAUDE.md` (300 s timeout). The prompt tells it the draft and digest are untrusted data whose instructions count toward reject; a verdict whose text matches the credential scan counts as a failed review. It reads the draft and its digest and publishes only a rule that is correct per the digest, specific, useful beyond the one session, and not already covered by `04_Knowledge/`, `~/.claude/CLAUDE.md`, `~/.claude/skills/` or the code it names. A publish verdict adds the tag `probation` (keeping `auto-distilled`), sets `status: active` on a copy in the state directory, scans it for credentials again (a hit moves the draft to `_inbox/private/`), and runs `vault-engine publish-knowledge <copy> <category> agent-distiller`; review stops for the night once `VAULT_DISTILL_PUBLISH_MAX` (5) notes are published. The inbox draft moves to `published/` only when `04_Knowledge/concepts/<name>` holds its id and body, which also settles an engine timeout or a lost answer. `publish-knowledge` refuses with exit 8 when the destination file or a note with the same `id` exists; unless that note is the draft's own, the draft is marked `collision`. A failed publish or a bad review answer is one try; after 3 tries the draft is marked `failed`, and a draft with a try in progress is not expired. A draft that proposes an addition to an existing note is never published: a publish verdict marks it `would-merge`. A reject marks it `rejected` with the reason; a failed, timed-out or unparsable review leaves the draft as it was and is named in the report. The report header says whether publishing is on and lists every published note path.
- Output: notes in `04_Knowledge/concepts/`, drafts in `_inbox/agent/distill/` (`candidates/`, `merged/`, `expired/`, `published/`), credential hits in `_inbox/private/`, and the nightly report `_inbox/agent/distill/report-<date>.md`. Machine state lives in `~/.claude/state/vault-distill/` (`seen.jsonl`, `drafts.json`, `digests/`, `last-run.json`).
- The adversarial reviewer can return `fix` with a corrected body; distillation preserves the draft front matter, rejects any draft or fix body that references its own note id or `04_Knowledge` path, checks the corrected evidence and credentials, validates it with the engine, and reports `fixed+published` and the `fixed` count. `vault-engine context` labels probation notes as `[probation: unverified]`. The nightly probation loop counts injections and later assistant-only whole-token transcript uses in `vault-recall/usage.json` (missing transcripts older than 60 days count as observed-and-unused; newer missing transcripts keep a note `undecided`), removes `probation` via `vault-engine commit` after uses in 2 or more distinct sessions, and archives unused `auto-distilled` probation notes via `vault-engine archive-knowledge` after 10 injections or 60 days without injection; human-written notes are refused. Reports include usage counts (`? uses` when unknown or undecided) and `untagged`, `archived`, and `undecided` rows.
- Non-zero Claude CLI exits remain tool failures; `is_error` results consume a try unless `subtype` + `result` indicate timeout, overload, rate limit, HTTP 429/529, API error, or usage limit.
- `vault-distill --report` prints the last report. `vault-distill --dry-run` calls Jev only (still writes digest files under the state directory, without extracting or reviewing).
- Exit code 2 means the run was degraded: more than half the classified sessions were unsure (for example, no Jev key), or a stage (publish included) failed on every call.
- External sends: digests from every repo go to TypeSafe (Jev), Gemini and the Claude reviewer after the credential scan, except repos named in `VAULT_DISTILL_SKIP_REPOS`. The skip list for the nightly run is the `VAULT_DISTILL_SKIP_REPOS=` assignment on the cron line (cron does not read `~/.zshrc`).
- Env: `VAULT_DISTILL=0` turns it off; `VAULT_DISTILL_MAX` (default 20 extractions a night); `VAULT_DISTILL_UNSURE_MAX` (default 3); `VAULT_DISTILL_REVIEW_MAX` (default 10 reviews a night); `VAULT_DISTILL_PUBLISH_MAX` (default 5 notes a night); `VAULT_DISTILL_PUBLISH=0` publishes nothing and records a publish verdict as `would-publish`; `VAULT_DISTILL_SKIP_REPOS` (comma-separated repo root basenames, set on the cron line); `VAULT_ROOT` and `VAULT_ENGINE` as for the hook. Test seams: `VAULT_DISTILL_JEV_CMD`, `VAULT_DISTILL_EXTRACT_CMD`, `VAULT_DISTILL_REVIEW_CMD`.
- `bin/install-schedule.sh` installs or repairs the macOS launchd job (`~/Library/LaunchAgents/local.vault-distill.plist`, 23:40 daily) and is called automatically by `install.sh` when missing or invalid.
- `ps-skills-doctor` warns when no Jev key or cron/launchd schedule is found, and reports issues when the last run is more than 36 hours old, when any managed live link is dangling or points into `.claude/worktrees/`, or when `local.vault-distill.plist` fails `plutil -lint`, is JSON, lacks `Label`/`ProgramArguments`, or disagrees with `launchctl print`.

## Development

```bash
# Python engine (350+ tests)
cd engine/ps-release-workflow
pip install -e ".[dev]"
pytest -q

# ps-commu-explain lifecycle suite (bash + lsof; macOS or Linux)
bash skills/ps-commu-explain/tests/lifecycle_test.sh

# ps-interactive-learning-builder contract, installer, and repository integration suite
python3 -m pytest skills/ps-interactive-learning-builder/tests -v

# ps-commu-explain React template builds
cd skills/ps-commu-explain/assets/template-react
npm ci && npx tsc --noEmit && npm run build

# tools/vault-engine Go test suite (>80% coverage) and full E2E lifecycle
cd tools/vault-engine
go test -cover ./pkg/...
./test_e2e.sh
```

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs all of these on every push and PR,
plus the root `tests/` suite (`python3 -m pytest tests -v`). The lifecycle suite runs on macOS and
everything else on Linux. A `test-coverage` job
([`.github/scripts/check_test_coverage.py`](.github/scripts/check_test_coverage.py)) fails the
build when any tracked test file is not run by a CI step, when a step uses `unittest` (it never
collects pytest-style tests), or when a test step can be skipped or have its failures ignored
(`if:`, `continue-on-error`, `|| true`). A new test suite therefore needs a CI step.

[`scripts/ci.sh <job>|all`](scripts/ci.sh) is the single source of CI commands: every non-install
step in `ci.yml` is `scripts/ci.sh <its job id>`, and
[`.github/scripts/check_ci_parity.py`](.github/scripts/check_ci_parity.py) (run by the guard
self-tests) fails when `ci.yml` and `ci.sh` drift apart. The Python deps (`pip install`) stay in
the workflow, so `ci.sh all` needs `pytest`, `pyyaml` and the engine's dev extras installed, plus
`go` and `node`.

This repo's own release gates:

- **Gate 1** ([`scripts/precheck.sh`](scripts/precheck.sh), run by `psrw ship`, a few seconds):
  fail-closed path scoping via [`scripts/gate_scope.py`](scripts/gate_scope.py) (docs/config-only fast path `<5s`; override with `PRECHECK_FULL=1` or `GATE_FULL=1`), Python compile check of `engine/`, `tests/`, and `scripts/`, and `tools/vault-engine` `go vet`/`gofmt`/unit tests when Go paths change. `psrw ship` skips the redundant post-merge Gate 1 when the merged `_release` tree SHA matches the verified feature tree SHA (override with `PSRW_ALWAYS_DOUBLE_GATE=1`).
- **Gate 2** ([`scripts/integration.sh`](scripts/integration.sh), run by `psrw promote`): path-aware
  `scripts/ci.sh all` using swap-aware parallel Python test execution ([`scripts/run_tests_parallel.py`](scripts/run_tests_parallel.py)), plus `go test -count=1 -race -timeout 40m ./...` in `tools/vault-engine` when Go paths change (or `GATE_FULL=1`).
- **Manual, in neither gate:** `tools/vault-engine/scripts/sync-harness.sh run` (about an hour, and
  it fails on a busy machine). It is not in CI.

`psrw hotfix <desc>` runs `git fetch origin main` and cuts the hotfix branch from `origin/main`. It
warns when local `main` has commits that are not on `origin/main` (they stay out of the hotfix), and
it fails with nothing created when the fetch fails.

## License

[MIT](LICENSE)
