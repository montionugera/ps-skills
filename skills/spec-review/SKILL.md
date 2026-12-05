---
name: spec-review
description: "Multi-lens review after brainstorming writes an R0 spec (or on 'spec review', 'multi-lens review'). Runs tech/product/UX/QA lenses + heavy audit before approval."
argument-hint: "<path to spec>"
---

# Spec Review

## Why this shape (evidence, 2026-10-15 research)

- Persona prompts ("you are a senior PM") don't improve accuracy; **checklists do**. Each lens is a checklist agent.
- Independent reviewers catch different problems; **debate between them collapses to early agreement**. Lenses run in parallel, isolated, and never see each other's output.
- LLM reviewers over-report (~24% false positives for UX). **Every finding must cite a real spec line and carry paste-ready fix text**, or it is dropped.
- Fewer, better questions beat more questions. **Answer from disk first; ask only what is high-impact and hard to reverse**; everything else becomes a flagged assumption.

## When to use

- `brainstorming` architectural path, after the spec is written + self-reviewed, before the R0 gate. This replaces the bare `self-grill-audit` call there.
- Any spec the user asks to have reviewed from several angles.

**When NOT to use:** bounded/R2 work (no spec); code diffs (`code-review`); live UI (`impeccable critique`). Plans skip the lenses (tech = `self-grill-audit` only) but still get the Heavy audit below.

## Process

### 1. Pick lenses (mechanical — grep the spec, don't judge)

| Lens | Runs when |
|---|---|
| Tech — `self-grill-audit` | always |
| QA — `spec-qa-lens` | always |
| Product — `spec-product-lens` | always (an R0 spec is by definition something others depend on) |
| UX — `spec-ux-lens` | Run `~/ps-skills/bin/jev-gate triage-spec --spec <spec-path> --hook-line` first (when available): if `ux_prob < 0.25`, skip `spec-ux-lens` even if generated filenames (`.svelte`, `.tsx`, `CSS`) appear in the spec. Fallback: `grep -inwE 'screen |

Announce the pick in one line: `Lenses: tech, qa, product, ux (UI terms found: "HUD", "modal")`.

### 2. Dispatch all picked lenses in ONE message (parallel, isolated)

- **Tech**: `self-grill-audit` step 1's prompt and checklist, with ONE change — replace its output instruction with the lens output contract (copy the "Output contract" block from `~/.claude/agents/spec-qa-lens.md`), mapping CRITICAL→blocker, HIGH→major, MEDIUM/LOW→minor. Repo file:line evidence goes in `problem`; `line`/`quote` still cite the spec. Its steps 2-4 (apply, ask, appendix) are replaced by this skill's steps 3-6 — never run its separate question call.
- **Others**: `Agent(subagent_type: spec-<lens>-lens)`. If that type isn't registered this session (file added mid-session), use `Agent(subagent_type: general-purpose, model: opus)` with "Read `~/.claude/agents/spec-<lens>-lens.md` and follow it as your instructions. Read-only: do not modify any file."
- **AGY**: each lens is `invoke_subagent(TypeName: "self", Model: "inherit", Workspace: "inherit")` told to read and follow its agent file; step 4's lookup is `invoke_subagent(TypeName: "research", Model: "flash", Workspace: "inherit")`.
- Prompt for each: the goal verbatim, the spec path (never paste the spec), the repo root. Nothing else — no other lens's output.

### 3. Merge (you, the orchestrator)

1. **Verify citations**: for each finding, `grep -nF` the quote in the spec. Quote not on (or within 2 lines of) the cited line → drop it. Count drops.
2. **Dedupe** by (line, problem): keep the highest severity; note `lenses: ux+qa` when more than one agreed — agreement raises priority.
3. **Drop** findings that are both `minor` and `confidence: low`.
4. **Cap**: ≤10 merged findings, blockers first.

### 4. Self-answer pass (before anything reaches the user)

For every `kind: question` finding, dispatch ONE read-only `Agent(model: sonnet, subagent_type: Explore)` with all the questions at once: "Answer each from the decision log `docs/superpowers/decisions/log.md`, `DESIGN.md`, `PRODUCT.md`, code, docs, memory, and git history — in that order. Reply per question: `answered: <answer> (source: path:line)` or `open`." Answered questions become issues with that answer as the fix.

### 5. Apply and decide

- **Issues** (blocker/major, and one-line minors): apply the fix text to the spec now (R2), **bottom of the file first** so cited line numbers stay valid. Verify the reviewer first — a finding that contradicts disk is a claim, not a fact. When two lenses propose conflicting fixes for the same line, that conflict is an open question, not an issue.
- **Open questions**: score each `impact (1-3) × irreversibility (1-3)`. The top ones (score ≥6, at most 3) go into the brainstorming R0 approval call as extra questions, recommended option first. **Do NOT open a separate `batch-grill` or `AskUserQuestion` round** — the approval gate is the one stop.
- Every other open question → write into the spec's Assumptions section: `ASSUMED: <default> — reversible: Y/N — raised by <lens>`. Any `reversible: N` assumption is also listed by name in the gate message text, so an irreversible default is never silent.

### 6. Record

Append to the spec:

```
## Appendix — spec review
- YYYY-MM-DD spec-review: lenses <list>. Findings <n raw> → <n merged> (<d> dropped: bad citation <a>, dup <b>, low-conf <c>).
  Applied: <one line per fix>. Answered from disk: <n>. Asked at gate: <n>. Assumed: <n>.
```

Then log the same counts as one JSONL event for the SDD metrics exporter, when the helper is installed. Use the repo's directory name as the project and the spec path relative to the repo root. Bracketed flags are optional: keep `--feature-id` only when the spec belongs to an `F-NNN` or `I-NNN`, and the Heavy audit group only when it ran (never pass `0` for a step that did not run). A missing helper or a failed call never blocks the review: note it in one line and go on.

```bash
command -v record-sdd-spec-review >/dev/null && record-sdd-spec-review \
  --project <repo> --spec-path <rel-path> --lenses <tech,qa,product,ux> \
  --raw-findings <n> --merged-findings <m> \
  --dropped-bad-citation <a> --dropped-dup <b> --dropped-low-conf <c> \
  [--feature-id <F-NNN>] \
  [--facts-true <t> --facts-total <total> --falsified-count <f> --diagram-findings <d> --reaudit-open <open>]
```

## Heavy audit (user, 2026-12-04: "For planning and spec, we should add heavy audit process on this step")

Runs on every spec and plan before the approval gate, including idea specs fanned out from an epic and their diagrams. Each step is a fresh, read-only agent that did not write the spec (Opus); the orchestrator only merges.

1. **Cited-fact check.** Re-open every `file:line` and code claim in the spec's facts / "Today" section and mark each `true`, `wrong (actual: ...)` or `moved (now at ...)`. A wrong fact that a design choice or an acceptance test rests on is a blocker. Runs in parallel with the lenses.
2. **Falsifier.** A second agent tries to disprove each blocker/major finding (from the lenses and step 1) and each load-bearing claim of the spec with the cheapest proof (grep, read, a tiny run). Disproved findings are dropped with the reason; disproved spec claims become blockers.
3. **Diagram check.** Every diagram or picture that comes with the spec or plan is checked box by box and arrow by arrow against the code (existing parts) and the spec (proposed parts). A label that disagrees with either is a finding. `validate.py --score` checks layout only and never counts as this check.
4. **Scoped re-audit.** After the one fix round, a fresh agent re-checks only the changed lines and the findings they claim to fix, and runs an open defect scan over them. No second fix round: anything still open goes to the gate as an open question.

Budget: the rule 7 limits apply (one fix round, one re-audit; kill past 60 min or 30M tokens). Record each step's counts in the appendix line (`facts <true>/<total>, falsified <n>, diagram findings <n>, re-audit <pass|n open>`).

## Common mistakes

- Letting lenses see each other's findings, or asking one agent to play all roles.
- Opening a second question round instead of folding into the approval gate.
- Keeping a finding whose quote isn't in the spec.
- Running the UX lens on a backend spec "just in case" — it costs an Opus run and returns noise.
- Treating the UX lens's user scenarios as user research. They are probes.
