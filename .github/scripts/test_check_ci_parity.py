"""Each case is a way CI and scripts/ci.sh could drift apart."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from check_ci_parity import check  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]

CI_SH = "JOBS=(alpha beta_two)\njob_alpha() {\n  true\n}\n\njob_beta_two() {\n  true\n}\n"
WORKFLOW = """jobs:
  alpha:
    steps:
      - uses: actions/checkout@v4
      - run: pip install pytest
      - run: scripts/ci.sh alpha
  beta-two:
    steps:
      - run: scripts/ci.sh beta-two
"""


def repo(tmp_path: Path, workflow: str = WORKFLOW, ci_sh: str = CI_SH) -> Path:
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / ".github/workflows/ci.yml").write_text(workflow)
    (tmp_path / "scripts/ci.sh").write_text(ci_sh)
    return tmp_path


def test_matching_repo_passes(tmp_path):
    assert check(repo(tmp_path)) == []


def test_real_repo_passes():
    assert check(ROOT) == []


def test_raw_command_step_fails(tmp_path):
    wf = WORKFLOW.replace("      - run: scripts/ci.sh alpha\n", "      - run: pytest -q\n")
    errors = check(repo(tmp_path, wf))
    assert any("alpha" in e and "pytest -q" in e for e in errors), errors


def test_step_calling_another_jobs_script_fails(tmp_path):
    wf = WORKFLOW.replace("scripts/ci.sh beta-two", "scripts/ci.sh alpha")
    errors = check(repo(tmp_path, wf))
    assert any("beta-two" in e for e in errors), errors


def test_ci_sh_job_no_workflow_calls_fails(tmp_path):
    errors = check(repo(tmp_path, ci_sh=CI_SH.replace("JOBS=(alpha beta_two)", "JOBS=(alpha beta_two orphan)") + "job_orphan() {\n  true\n}\n"))
    assert any("orphan" in e for e in errors), errors


def test_workflow_job_without_ci_sh_function_fails(tmp_path):
    wf = WORKFLOW + "  gamma:\n    steps:\n      - run: scripts/ci.sh gamma\n"
    errors = check(repo(tmp_path, wf))
    assert any("gamma" in e for e in errors), errors


@pytest.mark.parametrize("step", ["pip install -e .", "npm ci"])
def test_install_steps_are_setup(tmp_path, step):
    wf = WORKFLOW.replace("pip install pytest", step)
    assert check(repo(tmp_path, wf)) == []


@pytest.mark.parametrize("old,new", [
    ("      - run: scripts/ci.sh alpha\n", "      - run: scripts/ci.sh alpha\n        continue-on-error: true\n"),
    ("      - run: scripts/ci.sh alpha\n", "      - run: scripts/ci.sh alpha\n        if: false\n"),
    ("  alpha:\n", "  alpha:\n    continue-on-error: true\n"),
    ("  alpha:\n", "  alpha:\n    if: github.event_name == 'push'\n"),
])
def test_skippable_or_ignored_job_fails(tmp_path, old, new):
    errors = check(repo(tmp_path, WORKFLOW.replace(old, new, 1)))
    assert any("alpha" in e and ("continue-on-error" in e or "if:" in e) for e in errors), errors


@pytest.mark.parametrize("line", [
    "pip install x && pytest foo || true",
    "pip install x; scripts/ci.sh alpha",
    "pip install x || true",
])
def test_chained_install_line_is_not_setup(tmp_path, line):
    errors = check(repo(tmp_path, WORKFLOW.replace("pip install pytest", line)))
    assert any("alpha" in e for e in errors), errors


def test_ci_sh_function_missing_from_job_list_fails(tmp_path):
    errors = check(repo(tmp_path, ci_sh=CI_SH + "job_extra() {\n  true\n}\n"))
    assert any("extra" in e and "JOBS" in e for e in errors), errors
