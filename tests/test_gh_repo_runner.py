"""bin/gh-repo-runner: refuses public repos and bad input, never prints the token, never reports a failed step as done."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "gh-repo-runner"
TOKEN = "AAAA-SECRET-REG-TOKEN-ZZZZ"

GH_STUB = f"""#!/usr/bin/env bash
echo "gh $*" >> "$STUB_LOG"
if [ -n "${{GH_FAIL:-}}" ] && [[ "$*" == *"$GH_FAIL"* ]]; then echo "HTTP 401: Bad credentials" >&2; exit 1; fi
case "$*" in
  "api repos/o/pub --jq .visibility") echo public ;;
  "api repos/o/priv --jq .visibility") echo private ;;
  *registration-token*) [ -n "${{GH_EMPTY_TOKEN:-}}" ] || echo {TOKEN} ;;
  "api repos/o/priv/actions/runners --jq"*) echo 42 ;;
  "variable get CI_RUNNER"*)
    [ -n "${{CI_RUNNER_SET:-}}" ] && {{ echo '["ubuntu-24.04"]'; exit 0; }}
    echo "variable CI_RUNNER was not found" >&2; exit 1 ;;
esac
"""

DOCKER_STUB = """#!/usr/bin/env bash
echo "docker $* RUNNER_TOKEN_ENV=${RUNNER_TOKEN:+set}" >> "$STUB_LOG"
case "$1" in
  inspect) echo "${CONTAINER_RUNNING:-true}" ;;
  ps) [ -n "${CONTAINER_EXISTS:-}" ] && [[ "$*" == *" -a "* ]] && echo abc123 ;;
esac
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

    def run_script(self, *args, **env_extra):
        env = {**os.environ, "PATH": f"{self.tmp}:{os.environ['PATH']}", "STUB_LOG": str(self.log),
               "START_CHECK_SECONDS": "0", **env_extra}
        return subprocess.run([str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def assert_failed_without_success(self, p):
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("✅", p.stdout)

    def test_refuses_public_repo(self):
        p = self.run_script("o/pub", "start")
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("private repos only", p.stderr)
        self.assertNotIn("registration-token", self.log.read_text())
        self.assertNotIn("docker run", self.log.read_text())

    def test_guard_fails_closed_when_gh_errors(self):
        p = self.run_script("o/priv", "start", GH_FAIL="--jq .visibility")
        self.assert_failed_without_success(p)
        self.assertNotIn("registration-token", self.log.read_text())
        self.assertNotIn("docker run", self.log.read_text())

    def test_status_fails_loudly_on_public_repo(self):
        self.assertEqual(self.run_script("o/pub", "status").returncode, 3)

    def test_refuses_bad_input(self):
        self.assertEqual(self.run_script("o/priv", "explode").returncode, 2)
        for repo in ("noslash", "o/a/b", "o/.github", "o/x.y"):
            self.assertEqual(self.run_script(repo, "status").returncode, 2, repo)
        self.assertEqual(self.run_script("o/priv").returncode, 2)

    def test_start_passes_token_by_env_without_printing_it(self):
        p = self.run_script("o/priv", "start")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(TOKEN, p.stdout + p.stderr)
        run_line = next(line for line in self.log.read_text().splitlines() if line.startswith("docker run"))
        self.assertNotIn(TOKEN, run_line)
        self.assertIn("-e RUNNER_TOKEN ", run_line)
        self.assertIn("RUNNER_TOKEN_ENV=set", run_line)
        self.assertIn("--name priv-runner", run_line)
        self.assertIn("priv_runner_work:/home/runner/_work", run_line)
        self.assertIn("RUNNER_LABELS=self-hosted,linux", run_line)

    def test_start_refuses_empty_token(self):
        p = self.run_script("o/priv", "start", GH_EMPTY_TOKEN="1")
        self.assert_failed_without_success(p)
        self.assertNotIn("docker run", self.log.read_text())

    def test_start_fails_when_container_exits(self):
        self.assert_failed_without_success(self.run_script("o/priv", "start", CONTAINER_RUNNING="false"))

    def test_stop_deregisters_by_id_even_when_container_exited(self):
        p = self.run_script("o/priv", "stop", CONTAINER_EXISTS="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        log = self.log.read_text()
        self.assertIn("gh api -X DELETE repos/o/priv/actions/runners/42", log)
        self.assertIn("docker rm -f priv-runner", log)

    def test_stop_fails_when_deregistration_fails(self):
        self.assert_failed_without_success(self.run_script("o/priv", "stop", GH_FAIL="-X DELETE"))

    def test_use_self_hosted_fails_when_delete_fails(self):
        p = self.run_script("o/priv", "use-self-hosted", CI_RUNNER_SET="1", GH_FAIL="variable delete")
        self.assert_failed_without_success(p)

    def test_use_self_hosted_when_already_unset(self):
        p = self.run_script("o/priv", "use-self-hosted")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("variable delete", self.log.read_text())

    def test_status_fails_when_variable_unreadable(self):
        p = self.run_script("o/priv", "status", GH_FAIL="variable get")
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("not set", p.stdout)


if __name__ == "__main__":
    unittest.main()
