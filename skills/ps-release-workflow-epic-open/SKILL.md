---
name: ps-release-workflow-epic-open
description: "Use BEFORE capturing work bigger than one feature in a ps-release-workflow repo: creates E-NNN, then brainstorm and fan out. Only epic-run chains slices a human allowlisted."
---

# ps-release-workflow:epic-open

Open an epic: one outcome, delivered by several features, verified as a unit.

## Precondition

A release must be in progress (`psrw new-release` first) — epic metadata commits
route through the `_release` worktree.

## Run

    psrw epic open "<title>"

## Then

Brainstorm `E-NNN/spec.md` until the outcome and its slices are solid. Write
`E-NNN/verification.md` — what must be true once every slice has shipped. It is a
human-written statement only; the check that actually runs is the repo's `hooks.epic_check`.
Only then fan out. Never auto-chain open -> fanout -> refine -> claim. The sole exception
is the `epic-run` skill, which chains refine -> claim for slices a human allowlists.

## Refuses if

- no release is in progress
- the title is empty

Mechanics: `~/.claude/ps-release-workflow/docs/lifecycle.md#state-layout`
Flags: `psrw epic --help`
