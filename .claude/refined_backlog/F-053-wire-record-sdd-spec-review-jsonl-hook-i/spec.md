---
title: "Wire record-sdd-spec-review JSONL hook into spec-review Step 6"
id: F-053
status: refined
from_idea: I-069
---

# Wire record-sdd-spec-review JSONL hook into spec-review Step 6

## Problem

The SDD quality/flow metrics spec (`OpenBot/Shared/specs/2026-12-05-sdd-quality-flow-metrics-spec.md` §3.1) needs one
structured JSONL event per spec review. The helper exists (`record-sdd-spec-review`, symlinked into `~/.local/bin`),
but `spec-review/SKILL.md` Step 6 ("Record") only appends a prose appendix to the spec, so nothing calls it.

`spec-review` also lives outside this repo: `~/.claude/skills/spec-review` is a standalone directory (the Gemini and
Codex copies symlink to it), so it has no tests and no history.

## Why now

The exporter and dashboard are being built against `sdd-spec-reviews.jsonl`; forward events start only once Step 6
calls the helper.

## Sketch

1. Import the live `~/.claude/skills/spec-review/SKILL.md` verbatim as `skills/spec-review/SKILL.md`, so
   `install.sh` links it like every other skill (after promote: replace the standalone dir with the symlink).
2. Step 6: after appending the appendix, when `command -v record-sdd-spec-review` succeeds, run it with
   `--project --spec-path --lenses --raw-findings --merged-findings --dropped-bad-citation --dropped-dup
   --dropped-low-conf` (plus `--feature-id` when known) and, when the Heavy audit ran, `--facts-true --facts-total
   --falsified-count --diagram-findings --reaudit-open`. Missing helper or a failing call never blocks the review.
3. `tests/test_spec_review_skill.py` checks Step 6 documents the hook and every flag; when the helper is installed,
   every documented flag is one the helper's `--help` accepts.
4. README skill-table row.

## Acceptance criteria

- [ ] `skills/spec-review/SKILL.md` Step 6 contains a `command -v record-sdd-spec-review` guarded call naming all 13
      count/identity flags above.
- [ ] `tests/test_spec_review_skill.py` passes; it fails if any flag is removed from Step 6.
- [ ] With the helper installed, every `--flag` in Step 6 appears in `record-sdd-spec-review --help`.
- [ ] `tests/test_skill_frontmatter_budget.py` still passes (description <= 190 chars, valid frontmatter).
- [ ] Gate 1 (`psrw ship`) passes.
