#!/usr/bin/env bash
# Quick checks for a change to the platform itself (ADR-188), run by the platform in its test sandbox when it
# works on its own code ("平台自己" project): no network and no database there, so only what needs neither.
# The full suite (bash scripts/ci.sh: Postgres, frontend, smoke) runs on the owner's PC through the local CI
# gate (ADR-162) before the pull request is opened, and scripts/smoke-windows.ps1 after it (ADR-187).
set -uo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
fail=0
step() { echo "== $1"; shift; if "$@"; then echo "   ok"; else echo "   FAILED: $*"; fail=1; fi; }
# Caches outside the checkout, one per user (ADR-195): /tmp is shared, and a folder another user made first
# (a LocalCI runner, the CI agent) is not writable for the next one: ruff "Permission denied", mypy INTERNAL ERROR.
CACHES="${TMPDIR:-/tmp}/aiops-quick-check-$(id -u)"
export RUFF_CACHE_DIR="$CACHES/ruff"
step "Python compiles" "$PY" -c "import pathlib, sys; [compile(p.read_text('utf-8'), str(p), 'exec') for d in sys.argv[1:] for p in pathlib.Path(d).rglob('*.py')]" backend/app backend/tests scripts
if "$PY" -m ruff --version >/dev/null 2>&1; then
  step "ruff" "$PY" -m ruff check backend/app backend/tests
else
  echo "== ruff: not installed here, skipped (the local CI runs it)"
fi
if "$PY" -m mypy --version >/dev/null 2>&1; then
  step "mypy" bash -c "cd backend && '$PY' -m mypy --cache-dir '$CACHES/mypy' app"
else
  echo "== mypy: not installed here, skipped (the local CI runs it)"
fi
step "shell scripts parse" bash -c 'for f in scripts/*.sh; do bash -n "$f" || exit 1; done'
step "JSON files parse" "$PY" -c "import json,sys; [json.load(open(p, encoding='utf-8')) for p in ('docs/openapi.json','frontend/package.json')]"
if [ "$fail" -ne 0 ]; then
  echo "quick checks failed"
  exit 1
fi
echo "quick checks passed (the full suite runs in the local CI before the pull request)"
