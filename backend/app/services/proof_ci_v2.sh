#!/usr/bin/env bash
# AI Ops Centre CI (ADR-154). The same steps on GitHub Actions (self-hosted runner) and on the local CI
# agent: install from this checkout, run the tests, then the delivery smoke (scripts/smoke.sh).
# Exit 0 only when tests and smoke both pass. Runs as a normal user with no terminal.
set -u
cd "$(dirname "$0")/.."
export CI=1 AIOPS_CI=1 PIP_DISABLE_PIP_VERSION_CHECK=1 DEBIAN_FRONTEND=noninteractive
say() { echo "AIOPS-CI: $*"; }
fail() { say "$1=failed"; echo "$2" >&2; exit "${3:-1}"; }
ran=0
if [ -f scripts/test.sh ]; then
  echo "== tests: bash scripts/test.sh"
  bash scripts/test.sh || fail tests "scripts/test.sh failed"
  ran=1
else
  if find . -path ./.ci-venv -prune -o -path ./.git -prune -o \( -name 'test_*.py' -o -name '*_test.py' \) -print \
      | grep -q .; then
    # Outside the checkout (ADR-162): run in a developer's worktree it must leave nothing to commit.
    VENV="${AIOPS_CI_VENV:-$(mktemp -d "${TMPDIR:-/tmp}/aiops-ci-venv.XXXXXX")}"
    echo "== python: fresh venv $VENV"
    if ! python3 -m venv "$VENV"; then
      fail tests "python3 -m venv failed: install it once with  sudo apt-get install -y python3-venv" 2
    fi
    PY="$VENV/bin/python"
    "$PY" -m pip install -q --upgrade pip >/dev/null 2>&1 || true
    if [ -f requirements.txt ]; then "$PY" -m pip install -q -r requirements.txt || fail tests "pip install -r requirements.txt failed"; fi
    if [ -f requirements-dev.txt ]; then "$PY" -m pip install -q -r requirements-dev.txt || fail tests "pip install -r requirements-dev.txt failed"; fi
    if [ -f pyproject.toml ] || [ -f setup.py ]; then
      "$PY" -m pip install -q -e '.[dev]' 2>/dev/null || "$PY" -m pip install -q -e . || fail tests "pip install -e . failed"
    fi
    "$PY" -m pytest --version >/dev/null 2>&1 || "$PY" -m pip install -q pytest || fail tests "pip install pytest failed"
    echo "== tests: python -m pytest -q"
    "$PY" -m pytest -q || fail tests "pytest failed"
    ran=1
  fi
  if [ -f package.json ] && grep -q '"test"[[:space:]]*:' package.json; then
    command -v npm >/dev/null || fail tests "npm is not installed: sudo apt-get install -y nodejs npm" 2
    echo "== node: npm ci / npm install, then npm test"
    if [ -f package-lock.json ]; then npm ci --no-audit --no-fund || fail tests "npm ci failed"; else npm install --no-audit --no-fund || fail tests "npm install failed"; fi
    npm test || fail tests "npm test failed"
    ran=1
  fi
fi
[ "$ran" = 1 ] || fail tests "no tests found: add scripts/test.sh, Python tests (test_*.py) or an npm test script" 3
say "tests=passed"
if [ -f scripts/smoke.sh ]; then
  echo "== smoke: bash scripts/smoke.sh"
  bash scripts/smoke.sh || fail smoke "scripts/smoke.sh failed: the delivery does not install or start from scratch"
  say "smoke=passed"
else
  say "smoke=missing"
  echo "scripts/smoke.sh is missing: it must install from scratch and run the first real step (ADR-153)" >&2
  exit 4
fi
