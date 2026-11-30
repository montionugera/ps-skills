#!/usr/bin/env bash
# Single source of CI commands. .github/workflows/ci.yml calls `scripts/ci.sh <job>`
# for every non-setup step, and Gate 2 (scripts/integration.sh) calls `scripts/ci.sh all`.
# Job ids match ci.yml. Installs of Python deps (pip) stay in the workflow.
set -euo pipefail
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
cd "$(dirname "$SELF")/.."

JOBS=(test_coverage engine ps_interactive_learning_builder ps_commu_react_template vault_engine dispatch_agy_worker)

job_test_coverage() {
  python3 -m pytest .github/scripts -v
  python3 .github/scripts/check_test_coverage.py
}

job_engine() {
  (cd engine/ps-release-workflow && pytest -q -rs)
}

job_ps_interactive_learning_builder() {
  python3 -m pytest skills/ps-interactive-learning-builder/tests -v
}

job_ps_commu_react_template() {
  (cd skills/ps-commu-explain/assets/template-react && npm ci)
  (cd skills/ps-commu-explain/assets/template-react && npx tsc --noEmit)
  (cd skills/ps-commu-explain/assets/template-react && npm run build)
}

job_vault_engine() {
  (cd tools/vault-engine && go test -cover ./...)
  (cd tools/vault-engine && ./test_e2e.sh)
}

# pytest, not `unittest discover`: tests/ mixes unittest classes with pytest-style
# tests (fixtures/parametrize) that unittest never collects.
job_dispatch_agy_worker() {
  python3 -m pytest tests -v
}

# --- runner ---
run_job() {
  local id="${1//-/_}" job
  for job in "${JOBS[@]}"; do
    if [[ "$job" == "$id" ]]; then
      echo "== ci.sh $1"
      "job_$job"
      return
    fi
  done
  echo "unknown CI job: $1" >&2
  exit 2
}

run_all() {
  local failed=() job
  for job in "${JOBS[@]}"; do
    bash "$SELF" "${job//_/-}" || failed+=("${job//_/-}")
  done
  if (( ${#failed[@]} )); then
    echo "CI jobs failed: ${failed[*]}" >&2
    exit 1
  fi
}

case "${1:-}" in
  "") echo "usage: scripts/ci.sh <job>|all" >&2; exit 2 ;;
  all) run_all ;;
  *) run_job "$1" ;;
esac
