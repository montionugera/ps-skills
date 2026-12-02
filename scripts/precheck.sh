#!/usr/bin/env bash
# Gate 1 (precheck) - fast checks, no external services.
# Stamped by `psrw init`. `psrw ship` runs it before merging a feature into the release.
#
# Each slot_* function below is a labelled slot. To FILL a slot, replace its
# `unfilled` line with the real commands. If a slot truly does not apply to this
# repo, keep `unfilled` and add one comment line above it inside the function:
#     # n/a: the reason, in plain words
# An unfilled slot is reported loudly here and FAILS Gate 2 (integration.sh).
set -euo pipefail
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$SELF")/.."

UNFILLED_IS_FAILURE=0

# ---- slot runner (leave as is) ----------------------------------------------
FAILED=0
UNFILLED=0

unfilled() { return 1; }   # placeholder body; run_slot detects it from the source

slot_body() { sed -n "/^slot_$1() {/,/^}/p" "$SELF"; }

is_unfilled() { slot_body "$1" | grep -Eq '^[[:space:]]*unfilled[[:space:]]*$'; }

na_reason() {  # prints the reason when slot $1 carries a real "# n/a: ..." marker
  slot_body "$1" \
    | sed -n 's/^[[:space:]]*# n\/a: \([^<[:space:]].*\)$/\1/p' | head -n 1
}

run_slot() {
  SLOT=$1
  reason=$(na_reason "$SLOT")
  if [ -n "$reason" ]; then
    echo "-- $SLOT: n/a ($reason)"
    return 0
  fi
  # Unfilled is decided from the slot's SOURCE (it still holds the `unfilled`
  # line), never from an exit code a real tool could also return.
  if is_unfilled "$SLOT"; then
    echo "UNFILLED GATE SLOT: $SLOT"
    UNFILLED=$((UNFILLED + 1))
    if [ "$UNFILLED_IS_FAILURE" -ne 0 ]; then
      echo "FAILED: $SLOT"
      FAILED=$((FAILED + 1))
    fi
    return 0
  fi
  echo "== $SLOT"
  # Subshell with its own `set -e`, called outside any `if`, so the slot stops at
  # its FIRST failing command instead of reporting only the last one.
  set +e
  ( set -e; "slot_$SLOT" )
  rc=$?
  set -e
  if [ "$rc" -ne 0 ]; then
    echo "FAILED: $SLOT"
    FAILED=$((FAILED + 1))
  fi
}

# ---- scope classification (fail-closed) --------------------------------------
GATE_FULL_MODE=1
GATE_DOCS_ONLY=0
GATE_RUN_VAULT_ENGINE=1
GATE_RUN_PYTHON=1
GATE_RUN_REACT=1
GATE_REASON="fail-closed default"
if [ -f scripts/gate_scope.py ]; then
  if scope_out="$(python3 scripts/gate_scope.py --shell)"; then
    eval "$scope_out"
  else
    echo "⚠️  gate_scope.py failed — failing closed to full Gate 1 scope" >&2
  fi
fi

if [ "$GATE_DOCS_ONLY" -eq 1 ]; then
  python3 scripts/gate_scope.py --run-docs-fast-path
  echo "Gate 1: ok (docs/config fast path)"
  exit 0
fi

# ---- slots -------------------------------------------------------------------

# SLOT 1 - build / typecheck (e.g. `pnpm build && pnpm check`, `go vet ./...`, `mypy app`)
slot_build_typecheck() {
  if [ "$GATE_RUN_PYTHON" -eq 1 ]; then
    python3 -m compileall -q engine tests scripts
  else
    echo "⏭️  python compileall skipped ($GATE_REASON)"
  fi
  if [ "$GATE_RUN_VAULT_ENGINE" -eq 1 ]; then
    (
      cd tools/vault-engine
      go vet ./...
      unformatted="$(gofmt -l .)"
      if [ -n "$unformatted" ]; then
        echo "gofmt needed on:"
        echo "$unformatted"
        return 1
      fi
    )
  else
    echo "⏭️  vault-engine go vet/gofmt skipped ($GATE_REASON)"
  fi
}

# SLOT 2 - unit tests (e.g. `pnpm test:unit`, `pytest -q`, `go test ./...`)
slot_unit_tests() {
  # Only the suites that finish in seconds. The release tool's Python tests
  # and pkg/vaultsync run in Gate 2 (integration.sh).
  if [ "$GATE_RUN_VAULT_ENGINE" -eq 1 ]; then
    (
      cd tools/vault-engine
      pkgs="$(go list ./... | grep -v '/pkg/vaultsync$')"
      go test -count=1 $pkgs
    )
  else
    echo "⏭️  vault-engine unit tests skipped ($GATE_REASON)"
  fi
}

# SLOT 3 - fast static UI checks: lint for controls that cannot be clicked
# (handlers missing, unclosed containers, overlays covering buttons), e.g.
# `pnpm lint`, svelte-check, an antislop script. No browser here - that is Gate 2.
slot_static_ui_checks() {
  # n/a: this repo has no user interface
  unfilled
}

for slot in build_typecheck unit_tests static_ui_checks; do
  run_slot "$slot"
done

if [ "$FAILED" -gt 0 ]; then
  echo "Gate 1: $FAILED slot(s) failed"
  exit 1
fi
if [ "$UNFILLED" -gt 0 ]; then
  echo "Gate 1: passed, but $UNFILLED slot(s) are UNFILLED and checked nothing"
else
  echo "Gate 1: ok"
fi
