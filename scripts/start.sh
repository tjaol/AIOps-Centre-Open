#!/usr/bin/env bash
# Start (or update) the platform on macOS (Docker Desktop / OrbStack) or Linux. Safe to re-run.
#   ./scripts/start.sh            build what changed, start, wait until healthy, open the browser
#   AIOPS_NO_OPEN=1 ./scripts/start.sh   same, without opening the browser
# The first run writes .env with a random login token and database password, and picks free ports
# if 8080 / 8000 / 5432 are taken (ADR-055). Nothing has to be filled in by hand.
set -euo pipefail
cd "$(dirname "$0")/.."
t0=$(date +%s)

if ! docker info >/dev/null 2>&1; then
  echo "Docker is not running. Start Docker Desktop or OrbStack first." >&2
  exit 1
fi

port_busy() {  # port_busy PORT -> 0 if something on this machine listens on 127.0.0.1:PORT
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
  else
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
  fi
}
free_port() {  # free_port START -> first port from START on that nothing listens on
  local p=$1
  while port_busy "$p"; do p=$((p + 1)); done
  echo "$p"
}

if [ ! -f .env ]; then
  cp .env.example .env
  token=$(openssl rand -hex 24 2>/dev/null || LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 48)
  dbpw=$(openssl rand -hex 16 2>/dev/null || LC_ALL=C tr -dc 'a-f0-9' </dev/urandom | head -c 32)
  web=$(free_port 8080); api=$(free_port 8000); db=$(free_port 5432)
  # BSD sed (macOS) and GNU sed differ on -i; use a temp file instead.
  sed -e "s/^ADMIN_TOKEN=.*/ADMIN_TOKEN=${token}/" -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=${dbpw}/" \
      -e "s/^WEB_PORT=.*/WEB_PORT=${web}/" -e "s/^API_PORT=.*/API_PORT=${api}/" -e "s/^DB_PORT=.*/DB_PORT=${db}/" \
      -e "s#^NOTIFY_BASE_URL=.*#NOTIFY_BASE_URL=http://127.0.0.1:${web}#" \
    .env > .env.tmp && mv .env.tmp .env
  chmod 600 .env
  echo "Created .env with a random ADMIN_TOKEN and database password (ports: web ${web}, api ${api}, db ${db})."
fi

# Data safety: the data volumes exist (and are external, so nothing in compose deletes them), and the
# database is backed up into backups/auto before anything is rebuilt. See docs/operations.md "数据安全".
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep container paths as they are
./scripts/volumes.sh ensure
if docker compose ps --status running --services 2>/dev/null | grep -qx db && [ -z "${AIOPS_SKIP_BACKUP:-}" ]; then
  echo "Backing up the database before the rebuild (backups/auto)..."
  docker compose up -d db-backup >/dev/null
  if ! docker compose exec -T db-backup sh -c "tr -d '\r' < /opt/aiops/db-autobackup.sh | sh -s once pre-rebuild"; then
    echo "The backup failed, so nothing was rebuilt. Check: docker compose logs db db-backup" >&2
    echo "(To rebuild without a backup anyway: AIOPS_SKIP_BACKUP=1 ./scripts/start.sh)" >&2
    exit 1
  fi
fi

# Image layers, pip and npm downloads are cached (ADR-055): after the first build, a start with no
# code change takes seconds and a code change rebuilds only the app layer.
docker compose up -d --build --remove-orphans

port=$(grep -E '^WEB_PORT=' .env | cut -d= -f2); port=${port:-8080}
echo "Waiting for the API to become healthy..."
healthy=""
for _ in $(seq 1 180); do
  if curl -fsS "http://127.0.0.1:${port}/api/v1/health" >/dev/null 2>&1; then healthy=1; break; fi
  sleep 1
done
if [ -z "$healthy" ]; then
  echo "The API did not become healthy within 3 minutes. See: docker compose logs --tail=80 api" >&2
  exit 1
fi
url="http://127.0.0.1:${port}"
echo
echo "AI Ops Centre is running:  ${url}   (ready in $(( $(date +%s) - t0 )) s)"
# first-run.sh sets AIOPS_HIDE_TOKEN so the token never lands in its log file.
if [ -z "${AIOPS_HIDE_TOKEN:-}" ]; then
  if command -v pbcopy >/dev/null 2>&1; then
    grep -E '^ADMIN_TOKEN=' .env | cut -d= -f2 | tr -d '\r\n' | pbcopy
    echo "Login token copied to the clipboard: paste it on the login page."
  elif command -v clip.exe >/dev/null 2>&1; then
    # Windows (Git Bash): clip.exe is always there.
    grep -E '^ADMIN_TOKEN=' .env | cut -d= -f2 | tr -d '\r\n' | clip.exe
    echo "Login token copied to the clipboard: paste it on the login page. (Show it again: ./scripts/show-token.sh)"
  else
    echo "Admin token (paste it on the login page):"
    grep -E '^ADMIN_TOKEN=' .env | cut -d= -f2
  fi
fi
if [ -z "${AIOPS_NO_OPEN:-}" ] && [ -t 1 ] && command -v open >/dev/null 2>&1 && [ "$(uname -s)" = Darwin ]; then
  open "$url"
fi
# Windows (Git Bash / MSYS): open the default browser too.
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    if [ -z "${AIOPS_NO_OPEN:-}" ] && [ -t 1 ] && command -v cmd.exe >/dev/null 2>&1; then
      cmd.exe //c start "" "$url" >/dev/null 2>&1 || true
    fi ;;
esac
