---
title: "wave-team Claude-first model routing (drop stale Fable ban)"
id: F-048
status: refined
from_idea: I-064
---

# wave-team Claude-first model routing (drop stale Fable ban)

## Problem

`skills/wave-team/SKILL.md` still says "**NEVER** use Fable for any delegated lane, integrator, or falsifier."
The standing policy (JOYMIFY_POLICY.md §2, global Rule #8, updated 2026-12-04) removed the Fable ban:
Planner + Spec Builder + Falsifier prefer `fable` (medium+), 3D lanes run `opus` minimum, AGY is overflow only.
Agents following wave-team therefore route away from the preferred model.

## Why now

Policy changed 2026-12-04; the skill is symlinked live into every Claude/Gemini session.

## Sketch

Edit the Tri-Harness table's Claude Code row and replace the "Standing prohibitions" block with a
Claude-first routing block. Keep the `/teamwork` ban and add the `xhigh` ban. `validate_org.py` uses the
abstract tiers `pro/standard/flash`, so no validator change.

## Acceptance criteria

- [ ] `grep -rn "NEVER.*Fable" skills/` returns 0 matches.
- [ ] SKILL.md states: planner/spec/falsifier `fable` (medium+) allowed and preferred; 3D/modeling lanes `opus` minimum (or `fable` medium+), never below `opus` on Claude; general coding `opus`/`sonnet`; lookups `haiku`.
- [ ] SKILL.md keeps "NEVER `/teamwork`" and adds "NEVER `xhigh`" for wave lanes; AGY described as overflow only.
- [ ] `python3 skills/wave-team/scripts/validate_org.py validate .claude/team-org.json` exits 0; tests pass.
