#!/usr/bin/env bash
# Failure drills (ADR-059): break the running platform the way a home Mac does, check nothing is lost.
#   ./scripts/drill.sh                   all drills: worker_kill db_restart reboot  (about 3 minutes)
#   ./scripts/drill.sh worker_kill       one or more by name
# Uses only Mock agents (free). Each drill creates a "drill <name> <time>" project. Exit code 1 if any failed.
# The work is set up and checked by `python -m app.tools.drill` inside the api container; this script
# does the breaking: SIGKILL every worker, restart Postgres, or stop and start the whole stack.
# The drills need people's approvals to wait: while they run, the platform uses the Mock regression's settings
# (approval_policy = all, no delegate agent, no local CI merge gate); the values before are put back at the end.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env yet (run ./scripts/start.sh first)"; exit 1; }

step() {  # step settings|prepare|verify|restore ...   (token from the container's env, never on this command line)
  docker compose exec -T api sh -c 'exec python -m app.tools.drill --token "$ADMIN_TOKEN" "$@"' sh "$@"
}

wait_healthy() {
  local i
  for i in $(seq 1 90); do
    if docker compose exec -T api python -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health')" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  echo "the platform did not come back within 3 minutes"; docker compose ps; return 1
}

drills=("$@")
[ ${#drills[@]} -gt 0 ] || drills=(worker_kill db_restart reboot)
saved=$(step settings | tail -1)
[[ "$saved" == "{"* ]] || { echo "could not switch to the drill settings: $saved"; exit 1; }
restore() {
  wait_healthy >/dev/null 2>&1 || true
  step restore --saved "$saved" >/dev/null || echo "could not put the settings back; set them again: $saved"
}
trap restore EXIT
failed=()
for d in ${drills[@]+"${drills[@]}"}; do
  echo "== $d"
  t0=$SECONDS
  if ! tid=$(step prepare "$d" | tail -1) || ! [[ "$tid" =~ ^[0-9]+$ ]]; then
    echo "FAIL  $d  could not set up the drill: $tid"; failed+=("$d"); continue
  fi
  case "$d" in
    worker_kill)
      docker compose kill -s KILL worker >/dev/null
      sleep 3
      docker compose up -d worker >/dev/null ;;
    db_restart)
      docker compose restart db >/dev/null ;;
    reboot)
      docker compose down >/dev/null          # volumes are kept, as on a Mac restart
      docker compose up -d >/dev/null ;;
    *) echo "unknown drill $d (worker_kill db_restart reboot)"; exit 2 ;;
  esac
  wait_healthy
  up=$SECONDS
  step verify "$d" "$tid" || failed+=("$d")
  echo "   $d: $((SECONDS - t0))s (back up after the break at +$((up - t0))s)"
done
[ ${#failed[@]} -eq 0 ] && echo "ALL DRILLS PASSED" || { echo "FAILED: ${failed[*]-}"; exit 1; }
