#!/usr/bin/env python3
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "handoff" / "scripts" / "compact_core_note.py"


class CompactCoreNoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.note = Path(self.tmp.name) / "note.md"

    def run_compact(self, data, *args, env=None):
        self.note.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        before = hashlib.sha256(self.note.read_bytes()).hexdigest()
        r = subprocess.run([sys.executable, str(SCRIPT), str(self.note), *args], capture_output=True,
                           env={**os.environ, **(env or {})})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(hashlib.sha256(self.note.read_bytes()).hexdigest(), before)
        return r.stdout

    def assert_within(self, out, cap=2500):
        self.assertLessEqual(len(out), cap)
        return out.decode("utf-8")

    def test_small_note_passes_through_verbatim(self):
        body = "## Goal\n- keep it\n## Checklist\n- [x] done\n- ~~old~~\n"
        self.assertEqual(self.run_compact(body).decode(), body)

    def test_standard_note_keeps_goal_newest_key_and_open_items(self):
        key = "".join(f"- (2026-11-{i:02d}) decision {i} " + "d" * 60 + "\n" for i in range(1, 30))
        checklist = "".join(f"- [x] done {i}\n" for i in range(40)) + "- [ ] open item\n- ~~struck item~~\n"
        out = self.assert_within(self.run_compact("# Core Note: x\n## Goal\n- the goal\n## Key\n" + key + "## Checklist\n" + checklist))
        self.assertIn("- the goal", out)
        self.assertIn("decision 29 ", out)
        self.assertNotIn("decision 1 ", out)
        self.assertIn("- [ ] open item", out)
        self.assertNotIn("- [x] done", out)
        self.assertNotIn("struck item", out)
        self.assertIn(f"omitted/completed lines in {self.note}", out.splitlines()[-1])

    def test_real_shape_92kb_note_with_long_goal_and_dated_bullets(self):
        goal = "".join(f"- (2026-11-24, owner, verbatim) goal line {i} " + "ก" * 90 + "\n" for i in range(13))
        key = "".join(f"- (2026-11-{i % 28 + 1:02d}) key {i} " + "k" * 300 + "\n" for i in range(40))
        checklist = "".join(f"- [x] old {i} " + "x" * 300 + "\n" for i in range(150))
        checklist += "".join(f"- (2026-12-01, approval dialog) newest decision {i} " + "n" * 400 + "\n" for i in range(6))
        text = "# Core Note: big\n\n## Goal\n" + goal + "\n## Key\n" + key + "\n## Checklist\n" + checklist
        text += "x" * max(0, 92000 - len(text.encode()))
        out = self.assert_within(self.run_compact(text))
        self.assertIn("## Goal", out)
        self.assertIn("goal line 0 ", out)
        self.assertIn("key 39 ", out)
        self.assertIn("newest decision 5 ", out)
        self.assertNotIn("- [x] old", out)

    def test_thai_text_is_never_split_mid_character(self):
        line = "- " + "ภาษาไทย" * 200 + "\n"
        out = self.run_compact("## Goal\n" + line + "## Key\n" + line * 5 + "## Checklist\n" + line * 5)
        self.assert_within(out)

    def test_single_line_note_is_head_truncated(self):
        out = self.assert_within(self.run_compact("k" * 9000 + "TAIL"))
        self.assertTrue(out.startswith("kkkk"))
        self.assertNotIn("TAIL", out)

    def test_heading_variants_are_recognised(self):
        body = ("## Goal (owner, verbatim)\n- g\n## Key (owner's decisions)\n" + "- older\n" + "- k " * 400 + "\n- newest key\n"
                "## CHECKLIST\n- [ ] open\n")
        out = self.assert_within(self.run_compact(body))
        self.assertIn("## Goal (owner, verbatim)", out)
        self.assertIn("- newest key", out)
        self.assertIn("## CHECKLIST\n- [ ] open", out)

    def test_unstructured_note_keeps_first_five_and_newest_lines(self):
        out = self.assert_within(self.run_compact("".join(f"line {i:03d} " + "z" * 50 + "\n" for i in range(200))))
        self.assertIn("line 000", out)
        self.assertIn("line 004", out)
        self.assertNotIn("line 005", out)
        self.assertIn("line 199", out)
        self.assertIn("omitted/completed lines", out)

    def test_oversized_title_and_headings_stay_within_budget(self):
        body = "# " + "t" * 3000 + "\n## Key " + "h" * 3000 + "\n- newest\n## Goal\n- g\n"
        self.assert_within(self.run_compact(body))

    def test_only_fully_struck_lines_are_dropped(self):
        key = "- filler " + "f" * 3000 + "\n- ~~use redis~~ use postgres instead\n- ~~old rule~~ (superseded 2026-12-01)\n"
        out = self.assert_within(self.run_compact("## Goal\n- g\n## Key\n" + key))
        self.assertIn("use postgres instead", out)
        self.assertNotIn("old rule", out)

    def test_small_invalid_utf8_note_passes_through_as_valid_utf8(self):
        out = self.assert_within(self.run_compact(b"## Goal\n- ok \xff\xfe\n"))
        self.assertIn("- ok", out)

    def test_clipped_line_still_gets_the_pointer(self):
        out = self.assert_within(self.run_compact("## Goal\n- " + "g" * 3000 + "\n"))
        self.assertIn("omitted/completed lines", out)

    def test_max_bytes_flag_and_env(self):
        body = "".join(f"line {i:03d} " + "z" * 50 + "\n" for i in range(200))
        self.assert_within(self.run_compact(body, "--max-bytes", "1000"), 1000)
        self.assert_within(self.run_compact(body, env={"HERDR_HANDOFF_CORE_NOTE_MAX_BYTES": "800"}), 800)


if __name__ == "__main__":
    unittest.main()
