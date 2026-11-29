---
title: "vault-distill publishes notes an Opus reviewer with read access approves"
id: F-036
status: refined
from_idea: I-051
---

# vault-distill publishes notes an Opus reviewer with read access approves

Owner, 2026-11-29: "publish จริง" and "ทำให้คุณภาพสูงสุด". Core of I-043 slice 3 (R10a, R10af); the usage loop (R14-R15, R20-R21) and append-merge (R10b) stay in I-043.

## Problem (measured 2026-11-29)

- Nothing is ever published: shadow mode, and 41 of 44 candidates never reach review because review needs a second session (0 recurrences) or `high_stakes` >= 0.85 (max seen 0.84).
- Calibration (`~/.local/state/review-ledger/distill-calib/rated.jsonl`): Opus with read access judged 24 of 44 queued drafts publish-worthy; of the 20 it rejected, 9 duplicate something already in a skill, code or CLAUDE.md and 12 are partly wrong.
- Jev scores do not predict that verdict (AUC specific 0.66, novel 0.56, high_stakes 0.44), so they cannot be the publish gate.
- The current reviewer is a tool-less Gemini call; it cannot see skills or code, so it cannot catch the duplicates.

## Requirements

- R1. Review queue: every draft in state `candidate` or `would-publish` that has no review in the last 7 days, oldest first, at most `VAULT_DISTILL_REVIEW_MAX` (default 10) per night. Same-lesson merging stays; recurrence and `high_stakes` no longer gate entry.
- R2. Default reviewer: one `claude -p --model claude-opus-5-5` call per draft, read-only tools only (`Read`, `Grep`, `Glob`), working directory `$HOME`, given the draft path and digest path. It returns JSON `{"verdict": "publish"|"reject", "reason": str, "duplicate_of": str}`. It publishes only a rule that is correct per the digest, specific (names the tool, file, command or situation), useful beyond the one session, and not already covered in `04_Knowledge/`, `~/.claude/CLAUDE.md`, `~/.claude/skills/`, or the code it names. `VAULT_DISTILL_REVIEW_CMD` still overrides it (test seam).
- R2f. If the reviewer call fails, times out (300 s), or returns invalid JSON, the draft stays in its state, nothing is published for it, and the report names the failure.
- R3. Publish: when the verdict is publish and publishing is enabled, run `vault-engine publish-knowledge <draft> <category> agent-distiller` with the tag `probation` added, at most `VAULT_DISTILL_PUBLISH_MAX` (default 5) per night; the rest wait. State becomes `published`; the report lists each published note path.
- R4. Engine: `publish-knowledge` refuses with a non-zero exit when the destination file or a note with the same `id` already exists; the draft is marked `collision` and nothing is written.
- R5. Publishing is enabled unless `VAULT_DISTILL_PUBLISH=0` (owner decision 2026-11-29 replaces the R18 calibration marker; the evidence is the calibration file above). The report header says whether publishing is on.
- R6. A proposed-addition draft (names an existing note to extend) is never published by this feature; a publish verdict marks it `would-merge` and lists it in the report.
- R7. A reject verdict marks the draft `rejected` with the reason.

## Acceptance criteria

- [ ] Given 12 candidates and the review stub, when `vault-distill` runs, then 10 are sent to review, oldest first, and none of them needed a second session.
- [ ] Given 7 publish verdicts, when `vault-distill` runs, then 5 notes exist under `04_Knowledge/` tagged `probation` and `auto-distilled`, 2 drafts keep their state, and the report lists the 5 paths.
- [ ] Given a publish verdict for a draft whose destination already exists, then the existing file's sha256 is unchanged and the draft is `collision`.
- [ ] Given `VAULT_DISTILL_PUBLISH=0`, then `04_Knowledge/` is unchanged and the report says publishing is off.
- [ ] Given a reviewer that exits non-zero or prints invalid JSON, then nothing is published and the report names the failure.
- [ ] Given a proposed-addition draft with a publish verdict, then nothing is written and it is `would-merge`.
- [ ] `go test ./...` in `tools/vault-engine` covers the R4 refusal (path and id).
- [ ] The default reviewer command line contains `--model claude-opus-5-5` and only the read-only tools (unit test on the built argv).
