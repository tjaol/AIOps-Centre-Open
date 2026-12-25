#!/usr/bin/env bash
# CI of AI Ops Centre itself (ADR-155), run by the local CI agent (本机CI.cmd) in WSL on the owner's machine,
# for every pull request head and main. The result goes to GitHub as the commit status aiops/local-ci.
# Same checks as the backend / frontend / scripts jobs of .github/workflows/ci.yml:
#   scripts: shell syntax, bash 3.2 lint, work-brief self-test, compose file (first, on its own)
#   then at the same time (ADR-172; AIOPS_CI_PARALLEL=0 runs them one by one):
#   backend: locked deps in a venv kept per requirements.lock, pytest against a THROWAWAY Postgres container,
#     ruff, mypy
#   frontend (node:22 container): npm ci, API types match docs/openapi.json, vitest, build
#   stack (ADR-169): scripts/ci-stack.sh builds and starts the whole platform apart from the installed one, runs
#     the Mock regression and the failure drills, removes it all (AIOPS_CI_STACK=0 skips it: smoke=skipped)
# Never touches the running platform: no docker compose up/down of the install, no shared volumes or images;
# the test database is a separate container on a random local port, removed at the end.
#
# Never touches this folder either (ADR-169): unless it already runs in a throwaway clone (the CI agent sets
# AIOPS_CI=1), it copies the working tree (tracked and new files, not ignored ones) to a temporary folder and
# runs there. Run in a developer's or an agent's worktree, it leaves no .env, venv, node_modules or build
# output behind to be committed by accident.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
say() { echo "AIOPS-CI: $*"; }
# WSL puts the Windows folders on PATH (66 of them on the owner's PC). Looking for a program that is not installed asks
# each of them through /mnt/c: 2 to 20 s while the PC is busy, and tests that wait for such a program's caller went
# red. CI needs nothing from there. Only the drives: /mnt/wsl holds Docker's own files.
NO_DRIVES=$(printf '%s' "$PATH" | tr ':' '\n' | grep -vE '^/mnt/[A-Za-z](/|$)' | paste -sd: - || true)
[ -z "$NO_DRIVES" ] || export PATH="$NO_DRIVES"
if [ "${AIOPS_CI_PRIVATE:-}" != 1 ] && [ "${AIOPS_CI:-}" != 1 ]; then
  COPY=$(mktemp -d "${TMPDIR:-/tmp}/aiops-ci-copy.XXXXXX")
  trap 'rm -rf "$COPY"' EXIT
  if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    # --ignore-failed-read: a tracked file deleted in the working tree is simply not copied
    git -C "$ROOT" ls-files -z --cached --others --exclude-standard \
      | tar -C "$ROOT" --null --ignore-failed-read -T - -cf - 2>/dev/null | tar -xf - -C "$COPY"
  else
    tar -C "$ROOT" --exclude=.git -cf - . | tar -xf - -C "$COPY"
  fi
  echo "CI runs in a private copy: $COPY (this folder is not changed)"
  rc=0
  AIOPS_CI_PRIVATE=1 bash "$COPY/scripts/ci.sh" "$@" || rc=$?
  exit "$rc"
fi
# Every step prints the seconds since the start, so a slow run shows where the time went (ADR-160).
PART="${AIOPS_CI_PART_NAME:-}"
step() { echo; echo "===== [${PART:+$PART }+${SECONDS}s] $* ====="; }
need() { command -v "$1" >/dev/null || { echo "缺少 $1：$2" >&2; say "tests=failed"; exit 2; }; }
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}"

part_backend() {
  PG="aiops-ci-pg-$$-$RANDOM"
  # ADR-172: tests talk to Postgres over a Unix socket in a folder shared with the container (0.2 ms a query
  # on Docker Desktop + WSL), not through the published port (1.5-1.9 ms: Docker Desktop's port forwarding).
  # The suite makes millions of queries; the port stays as the fallback where a shared socket does not work.
  # The image's own socket folder stays as well (its first-start setup uses it); the shared one is extra, so the
  # image does not take our folder over (chown) and the run can remove it.
  PGSOCK=$(mktemp -d "${TMPDIR:-/tmp}/aiops-ci-pgsock.XXXXXX")
  chmod 777 "$PGSOCK"
  trap 'docker rm -f "$PG" >/dev/null 2>&1 || true; rm -rf "$PGSOCK"' EXIT
  step "backend: throwaway Postgres ($PG)"
  docker run -d --rm --name "$PG" --tmpfs /var/lib/postgresql/data -e POSTGRES_USER=aiops -e POSTGRES_PASSWORD=aiops \
    -e POSTGRES_DB=aiops_test -p 127.0.0.1::5432 -v "$PGSOCK:/aiops-sock" postgres:16-alpine \
    -c unix_socket_directories=/var/run/postgresql,/aiops-sock \
    -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c max_connections=300 >/dev/null
  PORT=$(docker port "$PG" 5432/tcp | head -1 | sed 's/.*://')

  # ADR-172: the venv is kept between runs under ~/.cache (like npm's cache), one per requirements.lock and
  # Python version, so the clone stays removable and an unchanged lock file costs no install (~55 s before).
  # It is built once, under a lock (the agent runs two jobs), and only ever read by the runs: the backend is
  # not installed into it (pytest's pythonpath and PYTHONPATH find `app`), so no run leaves its path inside.
  step "backend: venv for this requirements.lock (kept in $CACHE/aiops-ci-venv)"
  cd "$ROOT/backend"
  local store="$CACHE/aiops-ci-venv" key venv
  key=$( { python3 -c 'import sys; print(sys.version)'; cat requirements.lock; } | sha256sum | cut -c1-16)
  venv="$store/$key"
  mkdir -p "$store"
  (
    flock 9
    if [ -f "$venv/.complete" ] && "$venv/bin/python" -m pip check >/dev/null 2>&1; then
      echo "reusing $venv"
    else
      rm -rf "$venv"
      python3 -m venv "$venv"
      "$venv/bin/python" -m pip install -q --upgrade pip
      "$venv/bin/python" -m pip install -q --require-hashes -r requirements.lock
      echo "built $venv"
    fi
    touch "$venv/.complete"   # marks it complete and recently used
    # Old ones go: not one of the newest 3 and unused for 2 hours (longer than any run).
    { ls -1dt "$store"/*/ 2>/dev/null || true; } | tail -n +4 | while read -r old; do
      [ -n "$(find "$old.complete" -mmin -120 2>/dev/null)" ] || rm -rf "$old"
    done
  ) 9>"$store/.lock"
  PY="$venv/bin/python"
  export PYTHONPATH="$ROOT/backend"
  # No .pyc files in the clone: the stack part builds its image from backend/ at the same time.
  export PYTHONDONTWRITEBYTECODE=1
  # Over TCP: the image's first-start server listens on its socket only, then restarts as the real one.
  for _ in $(seq 60); do docker exec "$PG" pg_isready -h 127.0.0.1 -U aiops -d aiops_test >/dev/null 2>&1 && break; sleep 1; done
  export TEST_DATABASE_URL="postgresql+psycopg://aiops:aiops@/aiops_test?host=$PGSOCK"
  if ! "$PY" -c 'import psycopg, sys; psycopg.connect(sys.argv[1], connect_timeout=5).close()' \
      "postgresql://aiops:aiops@/aiops_test?host=$PGSOCK" >/dev/null 2>&1; then
    echo "the Postgres socket in $PGSOCK does not answer here: using the published port $PORT"
    export TEST_DATABASE_URL="postgresql+psycopg://aiops:aiops@127.0.0.1:${PORT}/aiops_test"
  fi
  # Before the tests: test_phase73 runs quick-check.sh, whose mypy starts from this cache (ADR-260).
  step "backend: ruff + mypy"
  "$PY" -m ruff check --no-cache app tests
  "$PY" -m mypy app
  # Shared with other pytest runs, never while a frontend part runs its tests (see part_frontend).
  exec 6>"$CACHE/aiops-ci-frontend.lock"
  if ! flock -n -s 6; then
    echo "a frontend part is running its tests on this machine: pytest waits until it is done"
    flock -s 6
  fi
  step "backend: pytest"
  # Parallel (pytest-xdist, one database per worker, ADR-160): ~6.5 min on one process, ~1 min on 8.
  # worksteal (ADR-172): an idle worker takes queued tests from a busy one, so a few long tests at the end
  # no longer leave the other workers waiting.
  "$PY" -m pytest -rfEs -p no:cacheprovider -n "${AIOPS_CI_WORKERS:-8}" --dist worksteal --durations=10
  flock -u 6
  exec 6>&-
}

part_frontend() {
  step "frontend (node:22 container, the same Node as frontend/Dockerfile)"
  # ADR-161: not the machine's own Node (Ubuntu ships 18): the image the web container is built with. Runs as
  # the agent's user, so the throwaway clone stays removable; npm's cache is kept between runs.
  local npm_cache="$CACHE/aiops-ci-npm"
  mkdir -p "$npm_cache"
  # ADR-172: the frontend's tests run with no pytest anywhere on this machine (this lock, held exclusively here,
  # is held shared by every pytest run). vitest's findBy / waitFor judge by the clock: next to pytest -n 8
  # (busy since its queries got fast) and the other slot's run, they went red at load 31-39 on 22 threads.
  exec 8>"$CACHE/aiops-ci-frontend.lock"
  if ! flock -n -x 8; then
    echo "pytest or another frontend part is running on this machine: waiting until it is done"
    flock -x 8
    step "frontend: the machine is free for the frontend's tests"
  fi
  SCHEMA_BEFORE=$(mktemp)
  trap 'rm -f "$SCHEMA_BEFORE"' EXIT
  cp "$ROOT/frontend/src/api/schema.gen.ts" "$SCHEMA_BEFORE"
  docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e CI=1 -e npm_config_cache=/npm-cache \
    -v "$npm_cache:/npm-cache" -v "$ROOT:$ROOT" -w "$ROOT/frontend" node:22-bookworm-slim \
    sh -c 'npm ci --no-audit --no-fund && npm run -s gen:api && npm test && npm run build'   # 3 vitest workers: CI=1 (vite.config.ts, ADR-192)
  # The API types must match docs/openapi.json (no git here: a private copy has no .git).
  if ! cmp -s "$SCHEMA_BEFORE" "$ROOT/frontend/src/api/schema.gen.ts"; then
    diff "$SCHEMA_BEFORE" "$ROOT/frontend/src/api/schema.gen.ts" | head -40 || true
    echo "frontend/src/api/schema.gen.ts is out of date: run make openapi" >&2
    exit 1
  fi
}

# One part on its own: `AIOPS_CI_PART_NAME=backend bash scripts/ci.sh` (how the parallel run below starts them,
# each a process of its own, so `set -e` stops that part at its first error).
case "$PART" in
  backend) part_backend; exit 0 ;;
  frontend) part_frontend; exit 0 ;;
  stack) exec bash "$ROOT/scripts/ci-stack.sh" ;;
  "") ;;
  *) echo "unknown part $PART (backend, frontend, stack)" >&2; exit 2 ;;
esac

need docker "在 Docker Desktop → Settings → Resources → WSL integration 里打开 Ubuntu"
docker info >/dev/null 2>&1 || { echo "docker 连不上（Docker Desktop 没开，或 Settings → Resources → WSL integration 里没打开 Ubuntu）" >&2; say "tests=failed"; exit 2; }
need python3 "wsl -u root apt-get install -y python3"
need flock "wsl -u root apt-get install -y util-linux"
python3 -c 'import ensurepip, venv' 2>/dev/null || { echo "缺少 python3-venv：wsl -u root apt-get install -y python3-venv" >&2; say "tests=failed"; exit 2; }

step "clean up after interrupted runs"
python3 scripts/ci-cleanup.py || true   # ADR-242: never what is in use, never the installed platform; never turns CI red

step "scripts"
for f in scripts/*.sh *.command; do bash -n "$f"; done
python3 scripts/bash32-lint.py   # ADR-207: the Mac runs these with its bash 3.2
python3 scripts/work-brief.py --self-test
# ADR-192: no action pinned to a Node 20 major (GitHub deprecated Node 20)
! grep -nE 'uses: *(actions/(checkout|setup-node|setup-python|upload-artifact|download-artifact|cache)@v[1-5]|docker/[a-z-]+-action@v[1-3])([^0-9]|$)' .github/workflows/*.yml || { echo "Node 20 action above: use the node24 major"; exit 1; }
[ -f .env ] || cp .env.example .env    # a private copy or the agent's throwaway clone, never the install folder
docker compose -p "aiops-ci-config-$$" config -q   # parses only: starts nothing

# ADR-172: backend, frontend and the stack drill share nothing (own Postgres container, own node container,
# own compose project), so they run at the same time, each into a log of its own; the logs are printed whole,
# one after the other, when all are done. A line says when each part ends. AIOPS_CI_PARALLEL=0: one by one.
PARTS=(backend frontend)
[ "${AIOPS_CI_STACK:-1}" = 0 ] || PARTS+=(stack)   # the whole platform, apart from the installed one (ADR-169)
LOGS=$(mktemp -d "${TMPDIR:-/tmp}/aiops-ci-logs.XXXXXX")
PIDS=()
# Stopped (the agent's timeout, Ctrl+C): stop the parts too, every process under them, innermost first (pytest
# workers before the part's shell, which waits for them before it runs its trap and removes its containers).
kill_tree() { local c; for c in $(pgrep -P "$1"); do kill_tree "$c"; done; kill -TERM "$1" 2>/dev/null || true; }
stop_parts() { local p; for p in ${PIDS[@]+"${PIDS[@]}"}; do kill_tree "$p"; done; wait; }
trap 'stop_parts; rm -rf "$LOGS"' EXIT
trap 'exit 143' TERM INT
# The backend's pytest workers run at a lower priority (nice 10): on a busy machine the frontend's vitest, whose
# findBy / waitFor wait on the clock, gets the CPU first (busy-machine false reds, ADR-167). pytest only waits.
run_part() {
  local name=$1 t0=$SECONDS rc=0 prio=()
  [ "$name" != backend ] || prio=(nice -n 10)
  AIOPS_CI_PART_NAME="$name" ${prio[@]+"${prio[@]}"} bash "$ROOT/scripts/ci.sh" >"$LOGS/$name.log" 2>&1 </dev/null || rc=$?
  echo "$rc $((SECONDS - t0))" >"$LOGS/$name.rc"
  echo "  [+${SECONDS}s] $name: $([ "$rc" = 0 ] && echo passed || echo "failed (exit $rc)") after $((SECONDS - t0))s"
}
# One run at a time on this machine runs its parts side by side: two such runs (the agent's two slots) loaded
# 22 threads to 39 and turned clock-bound tests red. A run that finds the other one doing it goes one by one,
# as before ADR-172 (the lock is let go when this run's processes end).
mkdir -p "$CACHE"
exec 7>"$CACHE/aiops-ci-parallel.lock"
if [ "${AIOPS_CI_PARALLEL:-1}" != 0 ] && ! flock -n 7; then
  echo "another CI run on this machine runs its parts side by side: this one runs them one after another"
  AIOPS_CI_PARALLEL=0
fi
if [ "${AIOPS_CI_PARALLEL:-1}" = 0 ]; then
  step "${PARTS[*]-}, one after another"
  for p in ${PARTS[@]+"${PARTS[@]}"}; do run_part "$p"; done
else
  step "${PARTS[*]-}, at the same time"
  for p in ${PARTS[@]+"${PARTS[@]}"}; do run_part "$p" & PIDS+=($!); done
  wait
  PIDS=()
fi
summary=()
for p in ${PARTS[@]+"${PARTS[@]}"}; do
  read -r rc secs <"$LOGS/$p.rc" || { rc=1; secs=?; }
  declare "rc_$p=$rc"
  summary+=("$p ${secs}s$([ "$rc" = 0 ] || echo " exit $rc")")
  echo; echo "########## $p (${secs}s, exit $rc) ##########"
  cat "$LOGS/$p.log"
done
step "done: ${summary[*]-}"
# The platform keeps only the end of this output (LOG_KEEP): say here again which tests failed (ADR-239).
for p in ${PARTS[@]+"${PARTS[@]}"}; do
  rc=rc_$p
  [ "${!rc}" = 0 ] || { echo "$p failed:"; grep -aE '^(FAILED|ERROR) |^E  | FAIL |error TS' "$LOGS/$p.log" | cut -c1-300 | tail -n 15 || true; }
done
# The verdict lines the platform reads (tests= and smoke=), and the exit code: 1 = the code fails a check,
# 2 = this machine could not run a check (ADR-156: no docker, ...), 0 = all passed. Red code wins over exit 2.
worst() {  # worst exit code of the given ones: 1 (red) over 2 (machine) over 0
  local out=0 rc
  for rc in "$@"; do
    case "$rc" in 0) ;; 2) [ "$out" = 1 ] || out=2 ;; *) out=1 ;; esac
  done
  echo "$out"
}
tests_rc=$(worst "${rc_backend:-1}" "${rc_frontend:-1}")
[ "$tests_rc" = 0 ] && say "tests=passed" || say "tests=failed"
stack_rc=${rc_stack:-skipped}
case "$stack_rc" in
  skipped) say "smoke=skipped"; stack_rc=0 ;;
  0) say "smoke=passed" ;;
  2) echo "the stack drill could not start on this machine (exit 2)" >&2 ;;
  *) say "smoke=failed" ;;
esac
exit "$(worst "$tests_rc" "$stack_rc")"
