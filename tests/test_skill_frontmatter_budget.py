#!/usr/bin/env python3
"""Every skills/*/SKILL.md description is loaded into every session, so keep it valid and short."""
import re
import unittest
from pathlib import Path

import yaml

SKILLS = Path(__file__).resolve().parent.parent / "skills"
MAX_DESCRIPTION = 190


def frontmatter(path):
    m = re.match(r"---\n(.*?)\n---\n", path.read_text(encoding="utf-8"), re.S)
    return yaml.safe_load(m.group(1)) if m else None


class SkillFrontmatterBudgetTest(unittest.TestCase):
    def test_every_skill_has_a_short_valid_frontmatter(self):
        paths = sorted(SKILLS.glob("*/SKILL.md"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(skill=path.parent.name):
                fm = frontmatter(path)
                self.assertIsInstance(fm, dict, "missing or invalid YAML frontmatter")
                self.assertTrue(str(fm.get("name") or "").strip(), "empty name")
                desc = str(fm.get("description") or "").strip()
                self.assertTrue(desc, "empty description")
                self.assertLessEqual(len(desc), MAX_DESCRIPTION, desc)


if __name__ == "__main__":
    unittest.main()
