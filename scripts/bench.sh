#!/usr/bin/env bash
# Speed check of the running platform (ADR-055). Mock agents only: free.
#   ./scripts/bench.sh            API response times, Start -> worker running, Mock task end to end
#   ./scripts/bench.sh --json     the same as JSON
# Creates one "bench <time>" project with 3 Mock tasks waiting for approval (ignore or cancel them).
# Wait a minute between two runs (it stays under RATE_LIMIT_PER_MINUTE).
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env yet (run ./scripts/start.sh first)"; exit 1; }
exec docker compose exec -T api sh -c \
  'exec python -m app.tools.bench --base-url http://127.0.0.1:8000 --token "$ADMIN_TOKEN" "$@"' sh "$@"
