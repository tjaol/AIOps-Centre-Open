#!/usr/bin/env bash
# Full-stack drill for the local CI (ADR-169): build this checkout's images, start the whole platform, run the
# Mock regression (./scripts/regression.sh, step 4 of first-run) and the failure drills (./scripts/drill.sh),
# then remove everything it made. Called by scripts/ci.sh; AIOPS_CI_STACK=0 skips it.
#
# It runs on the owner's machine next to the platform that is in use there, so it shares nothing with it:
# its own compose project name, its own image tag (never aiops-centre-backend:local), its own four volumes
# (the install's volumes have fixed names), no published ports (Docker picks free ones), and no web or backup
# container. The live platform, its data and its images are never touched.
#   bash scripts/ci-stack.sh            exit 0 = the platform builds, starts, passes the regression and drills
#   AIOPS_CI_DRILLS=0 bash scripts/ci-stack.sh   regression only
set -euo pipefail
cd "$(dirname "$0")/.."
# It writes .env (a token of its own): only ever in CI's private copy or the CI agent's fresh clone.
if [ "${AIOPS_CI_PRIVATE:-}" != 1 ] && [ "${AIOPS_CI:-}" != 1 ]; then
  echo "scripts/ci-stack.sh runs from scripts/ci.sh (which works in a private copy), not in this folder" >&2
  exit 2
fi
step() { echo; echo "===== [stack +${SECONDS}s] $* ====="; }
need() { command -v "$1" >/dev/null || { echo "缺少 $1：$2" >&2; exit 2; }; }
need docker "在 Docker Desktop → Settings → Resources → WSL integration 里打开这个发行版"
docker info >/dev/null 2>&1 || { echo "docker 连不上（Docker Desktop 没开，或 WSL integration 没打开）" >&2; exit 2; }
docker compose version >/dev/null 2>&1 || { echo "缺少 docker compose v2：升级 Docker Desktop" >&2; exit 2; }

ID="aiops-ci-stack-$$-$RANDOM"
VOLUMES=(pgdata workspaces codex-home claude-home)
# ADR-242: held as long as this run lives, however it ends. scripts/ci-cleanup.py of another run leaves a stack
# alone while its lock is held, and removes it once the lock is free (WSL or the PC stopped in the middle).
LOCKS="${XDG_CACHE_HOME:-$HOME/.cache}/aiops-ci-stacks"
mkdir -p "$LOCKS"
exec 5>"$LOCKS/$ID"
flock 5
OVERRIDE=$(mktemp "${TMPDIR:-/tmp}/$ID.XXXXXX.yml")
{
  echo "# Written by scripts/ci-stack.sh: keeps this throwaway stack apart from the installed platform."
  echo "name: $ID"
  echo "services:"
  echo "  api: {image: \"$ID-backend:ci\"}"
  echo "  worker: {image: \"$ID-backend:ci\"}"
  echo "  web: {profiles: [aiops-ci-off]}"
  echo "  db-backup: {profiles: [aiops-ci-off]}"
  echo "volumes:"
  for v in ${VOLUMES[@]+"${VOLUMES[@]}"}; do echo "  $v: {external: true, name: \"${ID}_$v\"}"; done
} > "$OVERRIDE"
export COMPOSE_PROJECT_NAME="$ID" COMPOSE_FILE="docker-compose.yml:$OVERRIDE" COMPOSE_PATH_SEPARATOR=":"
export API_PORT=0 DB_PORT=0 WEB_PORT=0 WORKER_REPLICAS=2 HOST_BROWSE_DIR=

cleanup() {
  local rc=$?
  step "clean up ($ID)"
  if [ "$rc" != 0 ]; then docker compose ps -a 2>/dev/null || true; docker compose logs --tail=60 api worker 2>/dev/null || true; fi
  docker compose down -t 5 --remove-orphans >/dev/null 2>&1 || true
  for v in ${VOLUMES[@]+"${VOLUMES[@]}"}; do docker volume rm -f "${ID}_$v" >/dev/null 2>&1 || true; done
  docker image rm -f "$ID-backend:ci" >/dev/null 2>&1 || true   # its layers stay in the build cache
  rm -f "$OVERRIDE" "$LOCKS/$ID"
  exit "$rc"
}
trap cleanup EXIT

# The stack's own settings: the shipped defaults (as a new install gets them), with a token of its own.
[ -f .env ] || cp .env.example .env
sed -i "s/^ADMIN_TOKEN=.*/ADMIN_TOKEN=ci-$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')/" .env
# ADR-172: a shorter job lease for this throwaway stack only. The worker_kill drill waits for the killed
# workers' leases to run out (60 s shipped); at 30 s the same expiry, worker_lost and recovery happen, just
# sooner. Heartbeats still come every lease/3 (10 s). AIOPS_CI_LEASE_SECONDS=60 runs it as shipped.
sed -i "s/^JOB_LEASE_SECONDS=.*/JOB_LEASE_SECONDS=${AIOPS_CI_LEASE_SECONDS:-30}/" .env
grep -q "^JOB_LEASE_SECONDS=" .env || echo "JOB_LEASE_SECONDS=${AIOPS_CI_LEASE_SECONDS:-30}" >> .env
# A fast machine sends the browser tests' requests at more than the shipped 600 a minute: then the platform answers 429.
sed -i "s/^RATE_LIMIT_PER_MINUTE=.*/RATE_LIMIT_PER_MINUTE=6000/" .env
grep -q "^RATE_LIMIT_PER_MINUTE=" .env || echo "RATE_LIMIT_PER_MINUTE=6000" >> .env
for v in ${VOLUMES[@]+"${VOLUMES[@]}"}; do docker volume create "${ID}_$v" >/dev/null; done
docker compose config --images | grep -q "^aiops-centre-backend:local$" && { echo "refusing: would use the installed image" >&2; exit 2; }

step "build ($ID-backend:ci)"
docker compose build --quiet api
step "start db, api, 2 workers"
docker compose up -d --no-build --wait --wait-timeout 300 db api worker
step "Mock regression (scripts/regression.sh)"
bash scripts/regression.sh
if [ "${AIOPS_CI_DRILLS:-1}" != 0 ]; then
  step "failure drills (scripts/drill.sh: kill workers, restart Postgres, restart the stack)"
  bash scripts/drill.sh
fi
step "stack passed"
