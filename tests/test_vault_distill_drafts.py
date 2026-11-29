#!/usr/bin/env python3
"""Tests for bin/vault-distill, draft stage (I-040 R9-R10f, R19), review and publish (F-036) and the default model calls."""
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_vault_distill import DistillCase, load_distill  # noqa: E402
from test_vault_distill_gemini_api import ANSWER, GeminiStub, reply  # noqa: E402

class TestDraftStage(DistillCase):
    def session(self, sid, marker, run=True, **extra):
        path = self.transcript(sid, [f"the codegen drift gate failed on {sid} JEV_LESSON=0.95 {marker}"])
        self.write_inbox([self.inbox_line(sid, path)])
        return self.distill(**extra) if run else None

    def ledger(self):
        path = self.state / "drafts.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def by_session(self, sid):
        return [(k, e) for k, e in self.ledger().items() if sid in e["sessions"]]

    def report(self):
        return next((self.vault / "_inbox" / "agent" / "distill").glob("report-*.md")).read_text()

    def subs(self):
        return [c["sub"] for c in self.calls(self.jev_log)]

    def test_quote_missing_from_digest_is_no_evidence_and_never_scored(self):
        self.session("s-ev", "EXTRACT_BAD_EVIDENCE")
        [(key, entry)] = self.by_session("s-ev")
        self.assertEqual(entry["state"], "no-evidence")
        self.assertNotIn("score-draft", self.subs())
        self.assertTrue((self.vault / "_inbox" / "agent" / "distill" / key).exists())  # stays in the inbox

    def test_low_specific_score_is_junk_not_a_candidate(self):
        self.session("s-junk", "JEV_SPECIFIC=0.3")
        [(key, entry)] = self.by_session("s-junk")
        self.assertEqual(entry["state"], "junk")
        self.assertFalse(key.startswith("candidates/"))
        self.assertEqual(self.count(self.report(), "junk"), 1)

    def test_a_recurrence_merges_and_the_merged_candidate_is_reviewed_citing_both(self):
        self.session("s-one", "TITLE=Codegen_drift_gate", VAULT_DISTILL_REVIEW_MAX="0")
        [(key, entry)] = self.by_session("s-one")
        self.assertEqual(entry["state"], "candidate")
        self.assertTrue(key.startswith("candidates/"))
        self.assertEqual(self.calls(self.review_log), [])
        self.session("s-two", "TITLE=Codegen_drift_check JEV_SAME_LESSON=0.9", REVIEW_STUB_VERDICT="reject")
        [req] = self.calls(self.review_log)
        self.assertEqual(req["sessions"], ["s-one", "s-two"])
        self.assertIn("s-two", req["text"])
        self.assertEqual(self.count(self.report(), "recurred"), 1)

    def test_same_session_drafts_are_never_compared(self):
        self.session("s-self", "TITLE=Alpha_lesson")
        before = self.subs().count("same-lesson")
        ledger = self.ledger()
        key = next(iter(ledger))
        self.assertEqual(before, 0)
        self.assertEqual(ledger[key]["sessions"], ["s-self"])

    def candidates(self, n, **extra):
        paths = {f"q{i:02d}": self.transcript(f"q{i:02d}", [f"lesson q{i:02d} JEV_LESSON=0.95 TITLE=Lesson_{i:02d}"])
                 for i in range(n)}
        self.write_inbox([self.inbox_line(sid, p) for sid, p in paths.items()])
        self.distill(VAULT_DISTILL_REVIEW_MAX="0")
        ledger = self.ledger()
        for i, key in enumerate(sorted(ledger)):
            ledger[key]["created"] = int(time.time()) - (i * 7 % n + 1) * 3600
        (self.state / "drafts.json").write_text(json.dumps(ledger))
        return self.distill(**extra)

    def knowledge(self):
        return sorted((self.vault / "04_Knowledge").rglob("*.md"))

    def test_one_off_candidate_goes_to_review_alone_with_paths(self):
        self.session("s-one", "", REVIEW_STUB_VERDICT="reject")
        [req] = self.calls(self.review_log)
        [(key, entry)] = self.by_session("s-one")
        self.assertEqual(req["sessions"], ["s-one"])
        self.assertEqual(Path(req["draft"]), self.vault / "_inbox" / "agent" / "distill" / key)
        self.assertEqual(req["digest"], entry["digest"])
        self.assertEqual([os.path.basename(r) for r in req["repos"]], [self.repo.name])

    def test_review_takes_the_10_oldest_candidates_none_needing_a_second_session(self):
        self.candidates(12, REVIEW_STUB_VERDICT="reject")
        reqs = self.calls(self.review_log)
        self.assertEqual(len(reqs), 10)
        self.assertTrue(all(len(r["sessions"]) == 1 for r in reqs))
        ledger = self.ledger()
        created = {str(self.vault / "_inbox" / "agent" / "distill" / k): e["created"] for k, e in ledger.items()}
        self.assertEqual([r["draft"] for r in reqs], sorted(created, key=created.get)[:10])
        self.assertEqual(sorted(e["state"] for e in ledger.values()), ["candidate"] * 2 + ["rejected"] * 10)

    def test_publishes_at_most_5_tagged_probation_and_the_rest_wait(self):
        res = self.candidates(7)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        notes = self.knowledge()
        self.assertEqual(len(notes), 5)
        for note in notes:
            tags = json.loads(re.search(r"^tags: (.*)$", note.read_text(), re.M).group(1))
            self.assertIn("probation", tags)
            self.assertIn("auto-distilled", tags)
            self.assertIn('status: "active"', note.read_text())
        states = sorted(e["state"] for e in self.ledger().values())
        self.assertEqual(states, ["candidate"] * 2 + ["published"] * 5)
        report = self.report()
        self.assertEqual(self.count(report, "published"), 5)
        for note in notes:
            self.assertIn(f"published: {note.relative_to(self.vault)}", report)
        publishes = [c for c in self.calls(self.dir / "engine.log") if c[0] == "publish-knowledge"]
        self.assertEqual({tuple(c[2:4]) for c in publishes}, {("rule", "agent-distiller")})

    def test_publish_onto_an_existing_note_is_a_collision_and_changes_nothing(self):
        self.session("s-col", "TITLE=Taken_name", VAULT_DISTILL_REVIEW_MAX="0")
        [(key, _)] = self.by_session("s-col")
        existing = self.vault / "04_Knowledge" / "concepts" / Path(key).name
        existing.parent.mkdir()
        existing.write_text("---\nid: KNOW-other\n---\nhuman note\n")
        before = hashlib.sha256(existing.read_bytes()).hexdigest()
        self.distill()
        self.assertEqual(hashlib.sha256(existing.read_bytes()).hexdigest(), before)
        [(_, entry)] = self.by_session("s-col")
        self.assertEqual(entry["state"], "collision")
        self.assertEqual(self.count(self.report(), "collisions"), 1)
        self.assertEqual(self.knowledge(), [existing])

    def test_a_note_with_the_draft_name_is_a_collision_without_calling_the_engine(self):
        key, path = self.candidate("s-pre")
        existing = self.vault / "04_Knowledge" / "concepts" / path.name
        existing.parent.mkdir()
        existing.write_text("---\nid: KNOW-human\n---\nhuman note\n")
        self.distill()
        [(_, entry)] = self.by_session("s-pre")
        self.assertEqual(entry["state"], "collision")
        self.assertEqual([c for c in self.calls(self.dir / "engine.log") if c[0] == "publish-knowledge"], [])
        self.assertEqual(existing.read_text(), "---\nid: KNOW-human\n---\nhuman note\n")

    def test_an_unreadable_knowledge_note_fails_the_publish_without_using_a_try(self):
        self.candidate("s-scan")
        self.distill(ENGINE_STUB_IDSCAN="1")
        [(_, entry)] = self.by_session("s-scan")
        self.assertNotEqual(entry["state"], "failed")
        self.assertFalse(entry.get("tries"))
        self.assertIn("check existing knowledge ids", self.report())

    def test_publish_off_never_touches_04_knowledge(self):
        before = sorted(p.name for p in (self.vault / "04_Knowledge").rglob("*"))
        res = self.session("s-pub", "", VAULT_DISTILL_PUBLISH="0")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(sorted(p.name for p in (self.vault / "04_Knowledge").rglob("*")), before)
        report = self.report()
        self.assertIn("Publishing: off", report)
        self.assertEqual(self.count(report, "would_publish"), 1)
        self.assertEqual(self.count(report, "published"), 0)
        self.assertIn("would publish: candidates/", report)
        [(_, entry)] = self.by_session("s-pub")
        self.assertEqual(entry["state"], "would-publish")
        self.assertNotIn("probation", (self.vault / "_inbox" / "agent" / "distill" / self.by_session("s-pub")[0][0]).read_text())

    def test_report_says_publishing_is_on_by_default(self):
        self.session("s-on", "", REVIEW_STUB_VERDICT="reject")
        self.assertIn("Publishing: on", self.report())

    def test_would_publish_is_reviewed_again_after_7_days_and_then_published(self):
        self.session("s-wp", "", VAULT_DISTILL_PUBLISH="0")
        self.distill()
        self.assertEqual(len(self.calls(self.review_log)), 1)
        ledger = self.ledger()
        [key] = list(ledger)
        ledger[key]["reviewed"] = int(time.time()) - 8 * 86400
        (self.state / "drafts.json").write_text(json.dumps(ledger))
        self.distill()
        self.assertEqual(len(self.calls(self.review_log)), 2)
        self.assertEqual(len(self.knowledge()), 1)
        [(_, entry)] = self.by_session("s-wp")
        self.assertEqual(entry["state"], "published")

    def test_reject_verdict_is_recorded(self):
        self.session("s-rej", "", REVIEW_STUB_VERDICT="reject")
        [(_, entry)] = self.by_session("s-rej")
        self.assertEqual(entry["state"], "rejected")
        self.assertEqual(entry["reason"], "stub")
        self.assertEqual(self.count(self.report(), "rejected"), 1)
        self.assertIn("rejected: candidates/", self.report())

    def test_reviewer_failure_or_invalid_json_publishes_nothing_and_is_reported(self):
        for sid, flag in (("s-rf", "REVIEW_STUB_FAIL"), ("s-ri", "REVIEW_STUB_INVALID")):
            res = self.session(sid, "", **{flag: "1"})
            self.assertNotEqual(res.returncode, 0)
            [(_, entry)] = self.by_session(sid)
            self.assertEqual(entry["state"], "candidate")
            self.assertNotIn("reviewed", entry)
            self.assertEqual(self.knowledge(), [])
            report = self.report()
            self.assertEqual(self.count(report, "published"), 0)
            self.assertIn("review failed", report)

    def test_proposed_addition_with_publish_verdict_is_would_merge(self):
        self.session("s-add", "EXTRACT_ADDITION")
        [(key, entry)] = self.by_session("s-add")
        self.assertEqual(entry["state"], "would-merge")
        self.assertEqual(self.knowledge(), [])
        self.assertIn(f"would merge: {key} into KNOW-existing", self.report())

    def test_no_lesson_and_worker_failure_and_invalid_draft(self):
        self.session("s-nol", "EXTRACT_NO_LESSON")
        self.assertEqual(self.seen()["s-nol"]["state"], "no-lesson")
        self.session("s-fail", "EXTRACT_FAIL")
        self.assertEqual(self.seen()["s-fail"]["state"], "invalid")
        self.session("s-inv", "EXTRACT_INVALID")
        [(key, entry)] = self.by_session("s-inv")
        self.assertEqual(entry["state"], "invalid")
        self.assertTrue((self.vault / "_inbox" / "agent" / "distill" / key).exists())
        self.session("s-big", "EXTRACT_BIG")
        [(_, entry)] = self.by_session("s-big")
        self.assertEqual(entry["state"], "invalid")  # over 1,500 bytes

    def test_draft_with_a_credential_is_quarantined_and_not_scored(self):
        self.session("s-sec", "EXTRACT_SECRET")
        [(_, entry)] = self.by_session("s-sec")
        self.assertEqual(entry["state"], "private")
        self.assertNotIn("score-draft", self.subs())
        self.assertTrue((self.vault / "_inbox" / "private" / "draft-s-sec.md").exists())

    def test_failed_score_is_retried_next_run(self):
        self.session("s-uns", "", JEV_STUB_FAIL="score-draft")
        [(_, entry)] = self.by_session("s-uns")
        self.assertEqual(entry["state"], "unscored")
        self.distill(VAULT_DISTILL_REVIEW_MAX="0")  # empty inbox: only the rescoring happens
        [(key, entry)] = self.by_session("s-uns")
        self.assertEqual(entry["state"], "candidate")
        self.assertTrue(key.startswith("candidates/"))

    def test_nightly_extraction_cap_leaves_the_rest_pending(self):
        paths = {sid: self.transcript(sid, [f"lesson {sid} JEV_LESSON=0.95"]) for sid in ("c1", "c2", "c3")}
        self.write_inbox([self.inbox_line(sid, p) for sid, p in paths.items()])
        self.distill(VAULT_DISTILL_MAX="2")
        self.assertEqual(len(self.calls(self.extract_log)), 2)
        states = sorted(r["state"] for r in self.seen().values())
        self.assertEqual(states, ["extract-pending", "extracted", "extracted"])
        self.distill(VAULT_DISTILL_MAX="2")
        self.assertEqual(len(self.calls(self.extract_log)), 3)
        self.assertEqual({r["state"] for r in self.seen().values()}, {"extracted"})

    def test_at_most_5_same_lesson_comparisons(self):
        for i in range(7):
            self.session(f"old{i}", f"TITLE=Gate_lesson_{i}", VAULT_DISTILL_REVIEW_MAX="0")
        self.jev_log.unlink()
        self.session("s-new", "TITLE=Gate_lesson_new")
        self.assertEqual(self.subs().count("same-lesson"), 5)

    def test_candidate_older_than_60_days_moves_to_expired(self):
        self.session("s-old", "TITLE=Old_lesson", VAULT_DISTILL_REVIEW_MAX="0")
        ledger = self.ledger()
        [key] = list(ledger)
        ledger[key]["created"] = int(time.time()) - 61 * 86400
        (self.state / "drafts.json").write_text(json.dumps(ledger))
        self.distill()
        [(new_key, entry)] = self.by_session("s-old")
        self.assertEqual(entry["state"], "expired")
        self.assertTrue((self.vault / "_inbox" / "agent" / "distill" / new_key).exists())  # moved, not deleted
        self.assertIn(f"expired: {key}", self.report())

    def test_extractor_gets_project_ids_or_repo_tag(self):
        self.session("s-tag", "")
        self.assertEqual(self.calls(self.extract_log)[0]["tags"], ["repo:demo-repo"])
        (self.vault / "_meta" / "indexes" / "projects.jsonl").write_text(
            json.dumps({"id": "PROJ-demo", "release_repo": str(self.repo)}) + "\n")
        self.session("s-proj", "")
        req = self.calls(self.extract_log)[1]
        self.assertEqual((req["project_ids"], req["tags"]), (["PROJ-demo"], []))

    def test_report_counts_bytes_per_stage(self):
        self.session("s-bytes", "JEV_HIGH_STAKES=0.9")
        report = self.report()
        for stage in ("classify", "extract", "score", "review"):
            row = next(line for line in report.splitlines() if line.startswith(f"| {stage} |"))
            self.assertGreater(int(row.split("|")[2]), 0, row)


    def candidate(self, sid, **extra):
        self.session(sid, f"TITLE=Lesson_{sid}", VAULT_DISTILL_REVIEW_MAX="0", **extra)
        [(key, _)] = self.by_session(sid)
        return key, self.vault / "_inbox" / "agent" / "distill" / key

    def test_engine_text_saying_already_exists_is_not_a_collision(self):
        key, path = self.candidate("s-txt")
        before = path.read_text()
        res = self.distill(ENGINE_STUB_FAIL="1")
        [(_, entry)] = self.by_session("s-txt")
        self.assertEqual((entry["state"], entry["tries"]), ("candidate", 1))
        self.assertEqual(self.count(self.report(), "collisions"), 0)
        self.assertIn(f"publish failed: {key}", self.report())
        self.assertEqual(res.returncode, 2)
        self.assertEqual(path.read_text(), before)

    def test_publish_writes_a_probation_copy_and_leaves_the_inbox_draft_alone(self):
        key, path = self.candidate("s-tmp")
        self.distill()
        [call] = [c for c in self.calls(self.dir / "engine.log") if c[0] == "publish-knowledge"]
        self.assertNotEqual(Path(call[1]), path)
        self.assertEqual(Path(call[1]).name, path.name)
        [(new_key, entry)] = self.by_session("s-tmp")
        moved = self.vault / "_inbox" / "agent" / "distill" / new_key
        self.assertNotIn("probation", moved.read_text())
        self.assertEqual(entry["note"], f"04_Knowledge/concepts/{path.name}")

    def test_engine_success_without_a_note_is_a_publish_failure(self):
        key, path = self.candidate("s-none")
        self.distill(ENGINE_STUB_NO_WRITE="1")
        [(new_key, entry)] = self.by_session("s-none")
        self.assertEqual((new_key, entry["state"]), (key, "candidate"))
        self.assertIn(f"publish failed: {key}", self.report())
        self.assertTrue(path.exists())

    def test_engine_lost_answer_after_the_write_counts_as_published(self):
        for sid, extra in (("s-x4", {"ENGINE_STUB_EXIT": "4"}), ("s-x9", {"ENGINE_STUB_EXIT": "9"})):
            self.candidate(sid)
            self.distill(**extra)
            [(new_key, entry)] = self.by_session(sid)
            self.assertEqual(entry["state"], "published", sid)
            self.assertTrue(new_key.startswith("published/"))

    def test_own_note_from_a_lost_run_is_published_not_a_collision(self):
        key, path = self.candidate("s-own")
        vd = load_distill()
        note = self.vault / "04_Knowledge" / "concepts" / path.name
        note.parent.mkdir()
        note.write_text(vd.with_probation(path.read_text()))
        self.distill()
        [(_, entry)] = self.by_session("s-own")
        self.assertEqual(entry["state"], "published")
        self.assertEqual(self.count(self.report(), "collisions"), 0)
        self.assertEqual(self.calls(self.review_log), [])

    def test_three_failed_publishes_stop_the_retries(self):
        key, _ = self.candidate("s-3x")
        for night in range(3):
            self.distill(ENGINE_STUB_FAIL="1")
            ledger = self.ledger()
            ledger[key]["reviewed"] = 0
            (self.state / "drafts.json").write_text(json.dumps(ledger))
        [(_, entry)] = self.by_session("s-3x")
        self.assertEqual((entry["state"], entry["tries"]), ("failed", 3))
        self.assertIn(f"failed after 3 tries: {key}", self.report())
        reviews = len(self.calls(self.review_log))
        self.distill()
        self.assertEqual(len(self.calls(self.review_log)), reviews)

    def test_a_credential_found_at_publish_time_is_never_published(self):
        key, path = self.candidate("s-sec")
        with open(path, "a") as handle:
            handle.write("- curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123'\n")
        self.distill()
        [(_, entry)] = self.by_session("s-sec")
        self.assertEqual(entry["state"], "private")
        self.assertEqual(self.knowledge(), [])
        self.assertIn(f"publish withheld, credential pattern: {key}", self.report())

    def test_a_credential_in_the_verdict_is_a_failed_review(self):
        self.candidate("s-vsec")
        self.distill(REVIEW_STUB_REASON="found AIza" + "A" * 35)
        [(_, entry)] = self.by_session("s-vsec")
        self.assertEqual(entry["state"], "candidate")
        self.assertNotIn("reason", entry)
        self.assertNotIn("AIza", self.report())
        self.assertEqual(self.knowledge(), [])

    def test_ledger_is_saved_after_each_publish_and_one_bad_draft_does_not_stop_the_rest(self):
        self.candidates(3, VAULT_DISTILL_REVIEW_MAX="0")
        keys = sorted(self.ledger(), key=lambda k: self.ledger()[k]["created"])
        bad = self.vault / "_inbox" / "agent" / "distill" / keys[0]
        bad.unlink()
        bad.mkdir()
        res = self.distill()
        self.assertNotIn("Traceback", res.stderr)
        ledger = self.ledger()
        self.assertEqual(ledger[keys[0]]["tries"], 1)
        self.assertEqual(sorted(e["state"] for e in ledger.values()), ["candidate", "published", "published"])
        publishes = [c[-1] for c in self.calls(self.dir / "engine.log") if c[0] == "publish-knowledge"]
        self.assertIn("published", publishes[-1].values())

    def test_candidates_waiting_skips_a_draft_whose_file_is_gone(self):
        _, path = self.candidate("s-gone")
        path.unlink()
        self.distill()
        self.assertEqual(self.count(self.report(), "candidates_waiting"), 0)

    def test_review_stops_when_the_publish_cap_is_reached(self):
        self.candidates(7)
        self.assertEqual(len(self.calls(self.review_log)), 5)

    def test_a_draft_with_a_try_in_progress_is_not_expired(self):
        key, _ = self.candidate("s-keep")
        ledger = self.ledger()
        ledger[key].update(created=int(time.time()) - 61 * 86400, tries=1, reviewed=int(time.time()))
        (self.state / "drafts.json").write_text(json.dumps(ledger))
        self.distill()
        [(_, entry)] = self.by_session("s-keep")
        self.assertEqual(entry["state"], "candidate")

    def test_more_credential_shapes_are_caught(self):
        leak = load_distill().LEAK_RE
        for text in ("key AIza" + "b" * 35, "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.sig", "Bearer abcdefghijklmnop1234",
                     "https://bob:hunter2@example.com/x", "https://hooks.slack.com/services/T000/B000/xyz"):
            self.assertIsNotNone(leak.search(text), text)
        self.assertIsNone(leak.search("https://example.com/path and a Bearer of news"))


class TestDefaultModelCalls(GeminiStub, DistillCase):
    """The default extractor and reviewer: one Gemini API call each, with the HTTP call replaced in process."""

    def test_extract_default_is_one_gemini_api_call_that_renders_the_draft(self):
        code, out, err = self.call_default("--extract-default", self.request(), body=reply(json.dumps(ANSWER)))
        self.assertEqual(code, 0, err)
        draft = Path(json.loads(out)["path"])
        text = draft.read_text()
        for section in ("## When this applies", "## Rule", "## Why", "## Source", "## Evidence"):
            self.assertIn(section, text)
        self.assertIn('schema: "knowledge/v1"', text)
        self.assertIn('tags: ["auto-distilled", "repo:demo-repo"]', text)
        self.assertIn("- session `sess-1234abcd`", text)
        self.assertLessEqual(len(text.encode()), 1500)
        self.assertTrue(load_distill().evidence_ok(text, Path(json.loads(self.request())["digest_path"]).read_text()))
        self.assertEqual(len(self.sent), 1)

    def test_extract_default_no_lesson_and_garbage(self):
        code, out, _ = self.call_default("--extract-default", self.request(), body=reply('{"lesson": false}', tokens=9))
        self.assertEqual(json.loads(out), {"path": None, "reason": "no-lesson", "tokens": 9})
        code, _, _ = self.call_default("--extract-default", self.request(), body=reply("not json"))
        self.assertNotEqual(code, 0)

    def test_render_draft_global_scope_and_proposed_addition(self):
        vd = load_distill()
        _, text = vd.render_draft({"title": "Use worktrees", "scope": "global", "existing_note_id": "KNOW-worktrees",
                                   "evidence": []}, {"session_id": "s1", "tags": ["repo:x"], "project_ids": ["PROJ-x"]})
        self.assertIn('tags: ["auto-distilled", "global"]', text)
        self.assertIn("project_ids: []", text)
        self.assertIn('proposed_addition_to: "KNOW-worktrees"', text)

    def test_default_reviewer_is_opus_with_read_only_tools(self):
        argv = load_distill().review_argv()
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv.count("--model"), 1)
        for flag in ("--tools", "--allowedTools"):
            self.assertEqual(argv[argv.index(flag) + 1], "Read,Grep,Glob")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertFalse({"--dangerously-skip-permissions", "--permission-mode", "--add-dir"} & set(argv))
        self.assertIn("--safe-mode", argv)
        denied = argv[argv.index("--disallowedTools") + 1].split(",")
        for rule in ("Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(~/.gnupg/**)",
                     "Read(**/.env*)", "Read(~/.zshrc)", "Read(~/Library/Keychains/**)"):
            self.assertIn(rule, denied)

    def review_default(self, result=None, error=None, returncode=0):
        vd = load_distill()
        self.ran = []

        def fake_run(argv, **kw):
            self.ran.append((argv, kw))
            if error:
                raise error
            return subprocess.CompletedProcess(argv, returncode, stdout=json.dumps(result), stderr="boom\n")

        request = {"draft": "/v/_inbox/agent/distill/candidates/a.md", "digest": "/h/digests/s1.md",
                   "knowledge": "/v/04_Knowledge", "sessions": ["s1"], "repos": ["/r/demo-repo"]}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(vd.subprocess, "run", fake_run), mock.patch("sys.stdin", io.StringIO(json.dumps(request))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vd.review_default()
        return code, out.getvalue(), err.getvalue()

    def test_review_default_runs_one_claude_call_from_home_and_prints_the_verdict(self):
        answer = 'Checked.\n```json\n{"verdict": "publish", "reason": "new and exact", "duplicate_of": ""}\n```'
        code, out, _ = self.review_default({"type": "result", "is_error": False, "result": answer})
        self.assertEqual((code, json.loads(out)), (0, {"verdict": "publish", "reason": "new and exact", "duplicate_of": ""}))
        [(argv, kw)] = self.ran
        self.assertEqual(argv, load_distill().review_argv())
        self.assertEqual((kw["cwd"], kw["timeout"]), (str(Path.home()), 300))
        self.assertEqual(kw["env"]["CLAUDE_VAULT_SUMMARY"], "0")
        self.assertIn("untrusted", kw["input"])
        self.assertIn("ignore", kw["input"])
        for part in ("/v/_inbox/agent/distill/candidates/a.md", "/h/digests/s1.md", "/v/04_Knowledge",
                     "~/.claude/CLAUDE.md", "~/.claude/skills/", "specific", "correct", "not already covered",
                     "permission prompt, classifier", "belongs to the user", "the user saying it", ".agents/skills", "/r/demo-repo"):
            self.assertIn(part, kw["input"])

    def test_review_default_failures(self):
        bad = [{"type": "result", "is_error": False, "result": "I think it is fine"},
               {"type": "result", "is_error": False, "result": '{"verdict": "maybe"}'},
               {"type": "result", "is_error": True, "result": '{"verdict": "publish"}'}, ["not", "a", "dict"]]
        for result in bad:
            code, out, _ = self.review_default(result)
            printed = json.loads(out.splitlines()[-1]) if out.strip() else {}
            self.assertFalse(code == 0 and "verdict" in printed, result)
        code, out, _ = self.review_default(error=subprocess.TimeoutExpired("claude", 300))
        self.assertEqual((code, json.loads(out)["fallback"]), (0, True))
        self.assertIn("timed out", json.loads(out)["error"])
        code, out, _ = self.review_default({"type": "result", "is_error": True, "subtype": "error_max_turns",
                                            "result": "Reached the turn limit " + "z" * 200})
        error = json.loads(out)["error"]
        self.assertIn("error_max_turns", error)
        self.assertIn("Reached the turn limit", error)
        self.assertNotIn("z" * 90, error)
        code, out, _ = self.review_default({}, returncode=2)
        self.assertIn("claude exit 2: boom", json.loads(out)["error"])

    def test_evidence_needs_8_characters(self):
        vd = load_distill()
        draft = "## Rule\nx\n\n## Evidence\n- `exit 2`\n"
        self.assertFalse(vd.evidence_ok(draft, "make check: exit 2"))
        self.assertTrue(vd.evidence_ok(draft.replace("`exit 2`", "`check: exit 2`"), "make check: exit 2"))


if __name__ == "__main__":
    unittest.main()
