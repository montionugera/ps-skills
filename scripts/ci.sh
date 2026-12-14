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
  (cd engine/ps-release-workflow && python3 ../../scripts/run_tests_parallel.py --runner pytest tests)
}

job_ps_interactive_learning_builder() {
  python3 -m pytest skills/ps-interactive-learning-builder/tests -v
}

job_ps_commu_react_template() {
  (cd skills/ps-commu-explain/assets/template-react && pnpm install --frozen-lockfile --prefer-offline)
  (cd skills/ps-commu-explain/assets/template-react && pnpm exec tsc --noEmit)
  (cd skills/ps-commu-explain/assets/template-react && pnpm run build)
}

job_vault_engine() {
  (cd tools/vault-engine && go vet ./...)
  (cd tools/vault-engine && go test -cover ./...)
  (cd tools/vault-engine && ./test_e2e.sh)
}

# pytest, not `unittest discover`: tests/ mixes unittest classes with pytest-style
# tests (fixtures/parametrize) that unittest never collects.
job_dispatch_agy_worker() {
  python3 scripts/run_tests_parallel.py --runner pytest tests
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
  local GATE_FULL_MODE=1 GATE_DOCS_ONLY=0 GATE_RUN_VAULT_ENGINE=1 GATE_RUN_PYTHON=1 GATE_RUN_REACT=1 GATE_REASON="fail-closed default"
  local scope_out
  if [ -f scripts/gate_scope.py ]; then
    if scope_out="$(python3 scripts/gate_scope.py --shell)"; then
      eval "$scope_out"
    else
      echo "⚠️  gate_scope.py failed — failing closed to full CI scope" >&2
    fi
  fi

  if [ "$GATE_DOCS_ONLY" -eq 1 ]; then
    python3 scripts/gate_scope.py --run-docs-fast-path
    return 0
  fi

  local failed=() job
  for job in "${JOBS[@]}"; do
    case "$job" in
      vault_engine)
        if [ "$GATE_RUN_VAULT_ENGINE" -ne 1 ]; then
          echo "⏭️  ci.sh ${job//_/-}: skipped ($GATE_REASON)"
          continue
        fi
        ;;
      engine|ps_interactive_learning_builder|dispatch_agy_worker)
        if [ "$GATE_RUN_PYTHON" -ne 1 ]; then
          echo "⏭️  ci.sh ${job//_/-}: skipped ($GATE_REASON)"
          continue
        fi
        ;;
      ps_commu_react_template)
        if [ "$GATE_RUN_REACT" -ne 1 ]; then
          echo "⏭️  ci.sh ${job//_/-}: skipped ($GATE_REASON)"
          continue
        fi
        ;;
    esac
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
