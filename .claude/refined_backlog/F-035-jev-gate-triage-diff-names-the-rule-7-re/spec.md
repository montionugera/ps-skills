---
title: "jev-gate triage-diff names the Rule 7 review seats"
id: F-035
status: refined
from_idea: I-050
---

# jev-gate triage-diff names the Rule 7 review seats

## Problem

Rule 7 changed on 2026-11-29 (replay benchmark): R1+ review is `security-reviewer` + `aios-silent-failures`,
plus `golang-reviewer` for Go; R2 is `code-reviewer` alone. `jev-gate triage-diff` still always proposes
`code-reviewer`, names `go-reviewer` (no such agent), and the agent-dispatch reminder hook still prints
"R1+/prod -> code-reviewer + language reviewer". Agents that follow either one dispatch the old, weaker pair.

## Why now

The SDD skill is about to size every batch review with `triage-diff`, so its seat list must be right.

## Sketch

`lenses_to_run` = `["code-reviewer"]` when the effective tier is `single_flash_reviewer`; otherwise
`["security-reviewer", "aios-silent-failures"]` plus the domain lenses whose probability clears 0.20, with
`golang-reviewer` replacing `go-reviewer` and the TypeScript/Python reviewers dropped (the benchmark showed
no gain over the pair). The reminder hook's Rule 7 sentence matches CLAUDE.md. The test stub gains a
`JEV_TIER=single` marker so the single path is tested.

## Acceptance criteria

- [ ] A Go diff (deep tier) gives `security-reviewer`, `aios-silent-failures`, `golang-reviewer`, and neither `code-reviewer` nor `go-reviewer`
- [ ] A diff carrying `JEV_TIER=single` gives exactly `["code-reviewer"]` and tier `single_flash_reviewer`
- [ ] The existing rust/godot/svelte/db-migration lens tests still pass
- [ ] `agent-dispatch-reminder.sh` prints the new R1+ pair, and its test passes
