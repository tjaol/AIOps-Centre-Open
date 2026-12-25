#!/usr/bin/env bash
# AI Ops Centre CI (ADR-154). The same steps on GitHub Actions (self-hosted runner) and on the local CI
# agent: install from this checkout, run the tests, then the delivery smoke (scripts/smoke.sh).
# Exit 0 only when tests and smoke both pass. Runs as a normal user with no terminal.
# It never changes the folder it is run in (ADR-169): outside a throwaway clone it copies the working tree
# (tracked and new files, not ignored ones) to a temporary folder and runs there, so a developer's or an
# agent's worktree gets no venv, node_modules, build output or test files to commit by accident.
set -u
# The repository root: this script's parent folder, or the current folder when the CI agent runs these steps
# from outside the repository (a repository without its own scripts/ci.sh).
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
IN_REPO=0
if [ "$(basename "$(dirname "$SELF")")" = scripts ]; then cd "$(dirname "$SELF")/.." && IN_REPO=1; fi
ROOT=$(pwd)
if [ "${AIOPS_CI_PRIVATE:-}" != 1 ] && [ "${AIOPS_CI:-}" != 1 ]; then
  COPY=$(mktemp -d "${TMPDIR:-/tmp}/aiops-ci-copy.XXXXXX")
  trap 'rm -rf "$COPY"' EXIT
  if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git -C "$ROOT" ls-files -z --cached --others --exclude-standard       | tar -C "$ROOT" --null --ignore-failed-read -T - -cf - 2>/dev/null | tar -xf - -C "$COPY"
  else
    tar -C "$ROOT" --exclude=.git -cf - . | tar -xf - -C "$COPY"
  fi
  echo "CI runs in a private copy: $COPY (this folder is not changed)"
  cd "$COPY" || exit 2
  [ "$IN_REPO" = 1 ] && SELF="$COPY/scripts/$(basename "$SELF")"
  rc=0
  AIOPS_CI_PRIVATE=1 bash "$SELF" "$@" || rc=$?
  exit "$rc"
fi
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
      if "$PY" -m pip install -q -e '.[dev]' 2>/dev/null || pip_said="$("$PY" -m pip install -q -e . 2>&1)"; then
        :
      elif [ -f setup.py ] || grep -Eq '^\[(project|tool\.poetry)\]' pyproject.toml; then
        # The project says it is an installable package, and it does not install: a real defect to fix.
        printf '%s\n' "$pip_said"
        fail tests "pip install -e . failed: the project declares a package ([project] in pyproject.toml or setup.py) but it does not install. Fix the packaging, e.g. [tool.setuptools] packages = [...] or a src/ layout"
      else
        # pyproject.toml only holds tool settings (pytest, ruff, ...): nothing to install, test the source tree.
        # What pip said is left out: its ERROR lines were taken for the reason of a red run (ADR-262).
        echo "== pyproject.toml has no [project] table: not a package, tests run from the source tree"
        export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
      fi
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
