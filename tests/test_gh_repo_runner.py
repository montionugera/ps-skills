"""bin/gh-repo-runner: refuses public repos and bad input, never prints the registration token."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "gh-repo-runner"
TOKEN = "AAAA-SECRET-REG-TOKEN-ZZZZ"

GH_STUB = f"""#!/usr/bin/env bash
echo "gh $*" >> "$STUB_LOG"
case "$*" in
  "api repos/o/pub --jq .visibility") echo public ;;
  "api repos/o/priv --jq .visibility") echo private ;;
  *registration-token*) echo {TOKEN} ;;
esac
"""

DOCKER_STUB = """#!/usr/bin/env bash
echo "docker $* RUNNER_TOKEN_ENV=${RUNNER_TOKEN:+set}" >> "$STUB_LOG"
[ "$1" = image ] && exit 0
exit 0
"""


class GhRepoRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name, body in (("gh", GH_STUB), ("docker", DOCKER_STUB)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(0o755)
        self.log = self.tmp / "log"
        self.log.touch()

    def run_script(self, *args):
        env = {**os.environ, "PATH": f"{self.tmp}:{os.environ['PATH']}", "STUB_LOG": str(self.log)}
        return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def test_refuses_public_repo(self):
        p = self.run_script("o/pub", "start")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("private repos only", p.stderr)
        self.assertNotIn("registration-token", self.log.read_text())
        self.assertNotIn("docker run", self.log.read_text())

    def test_refuses_bad_input(self):
        self.assertEqual(self.run_script("o/priv", "explode").returncode, 2)
        self.assertEqual(self.run_script("noslash", "status").returncode, 2)
        self.assertEqual(self.run_script("o/priv").returncode, 2)

    def test_start_passes_token_by_env_without_printing_it(self):
        p = self.run_script("o/priv", "start")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(TOKEN, p.stdout + p.stderr)
        log = self.log.read_text()
        run_line = next(line for line in log.splitlines() if line.startswith("docker run"))
        self.assertNotIn(TOKEN, run_line)
        self.assertIn("-e RUNNER_TOKEN ", run_line)
        self.assertIn("RUNNER_TOKEN_ENV=set", run_line)
        self.assertIn("--name priv-runner", run_line)
        self.assertIn("priv_runner_work:/home/runner/_work", run_line)
        self.assertIn("RUNNER_LABELS=self-hosted,linux", run_line)


if __name__ == "__main__":
    unittest.main()
