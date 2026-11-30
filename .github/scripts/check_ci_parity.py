"""Fail when .github/workflows/ci.yml and scripts/ci.sh drift apart.

scripts/ci.sh is the single source of CI commands (Gate 2 runs it too). Every
workflow `run:` step must be `scripts/ci.sh <its job id>`, apart from pure
install steps, and every `job_*` function in ci.sh must be called by a job.
"""
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from check_test_coverage import is_install, parse_ci_sh  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def check(root: Path) -> list[str]:
    errors: list[str] = []
    listed, bodies = parse_ci_sh((root / "scripts/ci.sh").read_text())
    ci_jobs = {name.replace("_", "-") for name in bodies}
    for name in sorted(set(bodies) - set(listed)):
        errors.append(f"scripts/ci.sh: job_{name} is not in JOBS, so `all` never runs it")
    for name in sorted(set(listed) - set(bodies)):
        errors.append(f"scripts/ci.sh: JOBS lists `{name}` but job_{name} is not defined")
    called: set[str] = set()
    wf = root / ".github/workflows/ci.yml"
    for job_id, job in (yaml.safe_load(wf.read_text()).get("jobs") or {}).items():
        for step in job.get("steps") or []:
            lines = [l.strip() for l in (step.get("run") or "").splitlines() if l.strip()]
            if all(is_install(l) for l in lines):
                continue
            for owner, name in ((job, "job"), (step, "step")):
                if "if" in owner or owner.get("continue-on-error"):
                    errors.append(f"{wf.name}:{job_id}: {name} running ci.sh must not set `if:` or `continue-on-error`")
            if lines != [f"scripts/ci.sh {job_id}"]:
                errors.append(f"{wf.name}:{job_id}: run step must be `scripts/ci.sh {job_id}`, got `{' ; '.join(lines)}`")
                continue
            called.add(job_id)
        if job_id not in ci_jobs:
            errors.append(f"{wf.name}:{job_id}: scripts/ci.sh has no job_ function for this job")
    for job in sorted(ci_jobs - called):
        errors.append(f"scripts/ci.sh job `{job}` is not called by any workflow job")
    return errors


def main() -> int:
    errors = check(ROOT)
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    if errors:
        return 1
    print("ok: ci.yml and scripts/ci.sh agree")
    return 0


if __name__ == "__main__":
    sys.exit(main())
