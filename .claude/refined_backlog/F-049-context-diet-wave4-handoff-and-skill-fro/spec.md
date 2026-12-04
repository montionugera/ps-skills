---
title: "context diet wave4 handoff and skill frontmatter"
id: F-049
status: refined
from_idea: I-065
---

# context diet wave4 handoff and skill frontmatter

Source plan: `~/OpenBot/Shared/briefs/context-diet-wave4-plan.md` (Rev 2, Audy preflight PASS WITH NOTES).

## Problem

- `herdr-handoff.sh` inlines up to 6 KB of the core note (`head -c 6144`), which keeps the stale top of a 92 KB note and drops the newest decisions.
- Handoff docs have no hard cap; oversized docs bloat every successor session.
- Many `skills/*/SKILL.md` `description:` fields exceed 150 chars and are loaded into every session's skill list.

## Why now

Context diet waves 1-3 landed; this is the remaining per-session token cost in ps-skills.

## Sketch

- `skills/handoff/scripts/compact_core_note.py`: read-only, 2500 B default, section budgets (Goal 900 / Key 900 newest / Checklist 500 open+newest), drop only ticked/struck lines, UTF-8 safe, head-truncate single-line input.
- `herdr-handoff.sh`: measure doc bytes before claim injection; fail closed `handoff_too_large` above 10240 B unless `--force`; dry-run warns only.
- Tighten `description:` scalars (<=150, <=180 for routing skills), body byte-identical.

## Acceptance criteria

- [ ] `compact_core_note.py` output <= max bytes, valid UTF-8, never mutates source; small notes pass through verbatim.
- [ ] Single-line oversize input is head-truncated (`"k"*9000+"TAIL"` drops TAIL).
- [ ] Handoff doc > 10240 B fails with `handoff_too_large` without mutating the doc or opening a tab; `--force` bypasses; `--dry-run` warns only.
- [ ] `tests/test_skill_frontmatter_budget.py` passes: every `skills/*/SKILL.md` parses with `yaml.safe_load`, non-empty name/description, description <= 190 chars.
- [ ] Edited SKILL.md bodies byte-identical (sha256) and `name:` unchanged.
