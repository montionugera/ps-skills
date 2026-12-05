#!/usr/bin/env python3
"""spec-review Step 6 must call record-sdd-spec-review with every count the SDD metrics exporter reads."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent / "skills" / "spec-review" / "SKILL.md"
HELPER = "record-sdd-spec-review"
REQUIRED_FLAGS = {
    "--project", "--spec-path", "--feature-id", "--lenses", "--raw-findings", "--merged-findings",
    "--dropped-bad-citation", "--dropped-dup", "--dropped-low-conf",
    "--facts-true", "--facts-total", "--falsified-count", "--diagram-findings", "--reaudit-open",
}


def step6_command() -> str:
    m = re.search(r"^### 6\. Record\n.*?^```bash\n(.*?)^```", SKILL.read_text(encoding="utf-8"), re.S | re.M)
    if not m:
        raise AssertionError("spec-review SKILL.md '### 6. Record' has no ```bash command block")
    return m.group(1)


def documented_flags(text: str) -> set[str]:
    return set(re.findall(r"--[a-z][a-z-]+", text))


class SpecReviewRecordHookTest(unittest.TestCase):
    def test_step6_calls_helper_only_when_installed(self):
        self.assertIn(f"command -v {HELPER} >/dev/null && {HELPER}", step6_command())

    def test_step6_names_every_flag(self):
        self.assertEqual(REQUIRED_FLAGS - documented_flags(step6_command()), set())

    def test_documented_flags_are_accepted_by_helper(self):
        if not shutil.which(HELPER):
            self.skipTest(f"{HELPER} not installed")
        help_text = subprocess.run([HELPER, "--help"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(documented_flags(step6_command()) - documented_flags(help_text), set())


if __name__ == "__main__":
    unittest.main()
