#!/usr/bin/env bash
# Run two small real tasks (Claude→Codex and Codex→Claude) and print a PASS/FAIL report.
#   ./scripts/smoke-real-agents.sh            leave final approvals for you in the web UI
#   ./scripts/smoke-real-agents.sh --approve  also approve them and check the merge
# Uses a new demo project, never your own ones. Costs a little usage on both accounts.
set -euo pipefail
cd "$(dirname "$0")/.."
exec docker compose exec -T api python -m app.tools.smoke "$@"
