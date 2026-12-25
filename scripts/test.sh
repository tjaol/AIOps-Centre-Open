#!/usr/bin/env bash
# Run backend tests against a throwaway Postgres container, then frontend tests.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose run --rm --no-deps -e TEST_DATABASE_URL="postgresql+psycopg://aiops:aiops@db:5432/aiops_test" \
  --entrypoint sh api -c '
    python - <<PY
import psycopg
with psycopg.connect("postgresql://aiops:aiops@db:5432/aiops", autocommit=True) as c:
    if not c.execute("select 1 from pg_database where datname=%s", ("aiops_test",)).fetchone():
        c.execute("create database aiops_test")
PY
    pytest -q && ruff check app tests && mypy app'
(cd frontend && npm ci --no-audit --no-fund && npm test && npm run build)
