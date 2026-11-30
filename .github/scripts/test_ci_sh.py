"""scripts/ci.sh's runner, exercised with stub job bodies instead of the real suites."""
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "scripts/ci.sh").read_text()
HEADER = SOURCE.split("\nJOBS=(", 1)[0] + "\n"
RUNNER = SOURCE.split("# --- runner ---\n", 1)[1]

STUBS = HEADER + """JOBS=(good_one bad_job good_two multi_step)
job_good_one() { echo ran-good-one; }
job_bad_job() { false; }
job_good_two() { echo ran-good-two; }
job_multi_step() { false; echo reached-after-failure; }
"""


def run(tmp_path: Path, *args: str, cwd: Path | None = None, path: str | None = None) -> subprocess.CompletedProcess:
    (tmp_path / "scripts").mkdir(exist_ok=True)
    script = tmp_path / "scripts" / "ci.sh"
    script.write_text(STUBS + "# --- runner ---\n" + RUNNER)
    return subprocess.run(["bash", path or str(script), *args], capture_output=True, text=True, cwd=cwd)


def test_all_works_when_called_by_a_relative_path_from_another_dir(tmp_path):
    r = run(tmp_path, "all", cwd=tmp_path / "scripts", path="ci.sh")
    assert "ran-good-one" in r.stdout and "No such file" not in r.stderr


def test_unknown_job_exits_2(tmp_path):
    r = run(tmp_path, "nope")
    assert r.returncode == 2 and "unknown CI job: nope" in r.stderr


def test_exported_job_function_is_not_a_job(tmp_path):
    script = tmp_path / "ci.sh"
    script.write_text(STUBS + "# --- runner ---\n" + RUNNER)
    r = subprocess.run(["bash", "-c", f"job_evil() {{ echo pwned; }}; export -f job_evil; bash {script} all"],
                       capture_output=True, text=True)
    assert "pwned" not in r.stdout


def test_failing_job_exits_nonzero(tmp_path):
    assert run(tmp_path, "bad-job").returncode != 0


def test_set_e_stays_on_inside_a_job(tmp_path):
    r = run(tmp_path, "multi-step")
    assert r.returncode != 0 and "reached-after-failure" not in r.stdout


def test_all_runs_every_job_and_reports_every_failure(tmp_path):
    r = run(tmp_path, "all")
    assert r.returncode == 1
    assert "ran-good-one" in r.stdout and "ran-good-two" in r.stdout
    assert "reached-after-failure" not in r.stdout
    assert "CI jobs failed: bad-job multi-step" in r.stderr
