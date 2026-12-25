#!/usr/bin/env bash
# Mock end-to-end regression against the running platform (ADR-040). Uses only Mock agents: free.
#   ./scripts/regression.sh                 all scenarios
#   ./scripts/regression.sh --only goal     one or more of: goal rework merge_queue document tester cancel
# Prints PASS / FAIL per scenario; exit code 1 if any failed. It creates one "regression <time>" project.
# While it runs, approval_policy is "all" with no delegate agent (every approval waits, also for other tasks);
# the settings in place before are put back at the end.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env yet (run ./scripts/start.sh first)"; exit 1; }
# Runs inside the api container, so the Mac needs no Python; the token comes from the container's env
# and never appears on the Mac's command line.
exec docker compose exec -T api sh -c \
  'exec python -m app.tools.regression --base-url http://127.0.0.1:8000 --token "$ADMIN_TOKEN" "$@"' sh "$@"
