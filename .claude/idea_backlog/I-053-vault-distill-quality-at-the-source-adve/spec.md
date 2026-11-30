---
title: "vault-distill quality at the source: adversarial reviewer that can fix, probation loop, precise drafts"
id: I-053
status: idea
---

# vault-distill quality at the source: adversarial reviewer that can fix, probation loop, precise drafts

## Problem

First two live nights after F-036 (2026-11-29/30): the Opus reviewer approved 7 notes; an independent adversarial check then removed 1 (taught agents to get around a permission classifier) and had to fix 4. Root causes:

1. The reviewer only answers publish/reject and is asked to judge, not to try to prove the draft wrong; it cannot repair a draft that is right but imprecise (wrong root cause named, missing scope such as "only under --strict-neural", stale /tmp evidence path).
2. The `probation` tag does nothing: I-043 R15, R20, R21 (used check, untag on use, archive unused) were never built; the report still says "used n/a".
3. The extractor truncates: `EXTRACT_SCHEMA` (bin/vault-distill ~874-881) caps evidence items at 160 chars, so one published note ended mid-sentence ("rebuilt on origin/main as"); its prompt does not ask for scope or a verified cause.
4. Deferred F-036 review Minors: a claude `is_error` result (e.g. `error_max_turns`) never costs a try, so a draft can be re-reviewed by Opus every night forever; the reviewer's Read deny list misses `~/.claude/.credentials.json`, `~/.kube/**`, `~/.docker/config.json`, `~/.npmrc`.

## Why now

The owner asked for root-cause fixes and does not want to check notes by hand ("ไม่อยากอ่านเอง"). A second Opus pass would be a patch on a weak first pass; the fix belongs in the first pass.

## Sketch

- R1 Reviewer stance: the prompt tells the reviewer to try to prove the draft wrong: check each claim against the digest and against the code, docs or tool it names (Read/Grep/Glob), check that the named cause is the real one and that scope (repo, mode, flag) is stated.
- R2 Fix verdict: the answer may be `{"verdict": "fix", "reason", "duplicate_of", "body": "<corrected markdown body>"}`. vault-distill keeps the draft's own front matter (id, schema, tags, kind, sessions) unchanged, replaces only the body, then runs the same checks as any draft before publishing: LEAK_RE, engine `validate`, the evidence check. A failed check is a failed try. The report lists such notes as `fixed+published: <path> (<reason>)`.
- R3 Probation loop per I-043: R15 used check (a session that got the note injected and whose transcript after the injection contains the note id or path marks it used; counts in `~/.claude/state/vault-recall/usage.json`), R20 (a probation note used once loses the tag via `vault-engine commit`), R21 (a probation note with >=10 injections and 0 uses, or not injected for 60 days, is archived via the engine and listed in the report; notes without `auto-distilled` are never auto-archived). The report's "used n/a" becomes real numbers.
- R4 Recall marks a probation note as unverified in the injected line (e.g. `[probation: unverified]`).
- R5 Extractor: evidence items up to 300 chars, cut at a word boundary with "…" when longer, never mid-word; the prompt asks the extractor to state scope (repo, mode, flag) and to name a cause only when the session verified it.
- R6 Minors: an `is_error` result counts a try unless its subtype is a timeout/overload/rate-limit; the deny list gains the four paths above.

## Acceptance criteria

- [ ] Reviewer prompt contains the adversarial instructions (prove it wrong, check claims against digest and named code, cause and scope) and the `fix` verdict format; a test asserts both.
- [ ] A `fix` verdict publishes the corrected body under the original front matter: a test shows id/tags/schema unchanged, body replaced, `probation` tag present.
- [ ] A `fix` body that fails LEAK_RE or engine validate, or is empty, is a failed try and nothing is published.
- [ ] Real Opus run (one call each) on the 2026-11-29 drafts: classifier-bypass draft -> reject; decimation draft -> fix (scope `--strict-neural` stated) or reject as duplicate; bash 3.2 draft -> publish.
- [ ] Given a probation note injected into a session whose later transcript cites its id, when vault-distill runs, then usage.json counts 1 use and the note no longer has the `probation` tag.
- [ ] Given a probation `auto-distilled` note with 10 injections and 0 uses (or no injection for 60 days), when vault-distill runs, then it is archived through the engine and listed in the report; a human-written note with the same counts is not archived.
- [ ] vault-recall output marks probation notes as unverified; a test covers it.
- [ ] Extractor schema allows 300-char evidence; a 400-char evidence string is cut at a word boundary ending in "…"; the prompt asks for scope and a verified cause.
- [ ] `is_error` with subtype `error_max_turns` costs a try; one with an overload/timeout subtype does not.
- [ ] Deny list includes `Read(~/.claude/.credentials.json)`, `Read(~/.kube/**)`, `Read(~/.docker/config.json)`, `Read(~/.npmrc)`.
- [ ] README.md updated (fix verdict, probation loop, report rows).
