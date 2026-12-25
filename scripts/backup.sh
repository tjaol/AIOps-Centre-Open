#!/usr/bin/env bash
# Back up the platform (ADR-041): the database and the project repositories / worktrees.
#   ./scripts/backup.sh                 -> backups/<date-time>/{db.dump,workspaces.tgz,manifest.txt}
#   ./scripts/backup.sh --with-logins   also the agent logins (~/.claude, ~/.codex in the containers)
# Keeps the newest $BACKUP_KEEP backups (default 7). The stack must be running.
# The db-backup container also dumps the database by itself every day into backups/auto (docker-compose.yml).
# Not included: .env (it holds the admin token and passwords; keep your own copy somewhere safe).
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$PATH:/usr/local/bin:/opt/homebrew/bin:$HOME/.orbstack/bin"   # launchd (ADR-047) starts with a bare PATH
export MSYS_NO_PATHCONV=1   # Git Bash on Windows would turn /workspaces into C:/Program Files/Git/workspaces
envval() { v=$( { grep -E "^$1=" .env 2>/dev/null || true; } | tail -1 | cut -d= -f2-); echo "${v:-$2}"; }
with_logins=false
[ "${1:-}" = "--with-logins" ] && with_logins=true

docker compose ps --status running --services 2>/dev/null | grep -qx db || { echo "the db container is not running (./scripts/start.sh)"; exit 1; }
docker compose ps --status running --services 2>/dev/null | grep -qx api || { echo "the api container is not running (./scripts/start.sh)"; exit 1; }
user=$(envval POSTGRES_USER aiops); db=$(envval POSTGRES_DB aiops)
mkdir -p backups && { chmod 700 backups 2>/dev/null || true; }
dest="backups/$(date +%Y%m%d-%H%M%S)"
mkdir "$dest"

echo "database      -> $dest/db.dump"
docker compose exec -T db pg_dump -U "$user" -d "$db" -Fc > "$dest/db.dump"
echo "workspaces    -> $dest/workspaces.tgz"
# ADR-222: the chat snapshots (chat-conversations/) are copies of main, made again for every answer: not backed up
docker compose exec -T api tar -C /workspaces --exclude='./projects/*/chat-conversations' --exclude='./chat-conversations' \
  --exclude='./voice' --exclude='./video/models' \
  -czf - . > "$dest/workspaces.tgz"
if $with_logins; then
  echo "agent logins  -> $dest/logins.tgz (contains credentials: keep it private)"
  docker compose exec -T api tar -C /home/app -czf - .claude .codex > "$dest/logins.tgz"
  chmod 600 "$dest/logins.tgz"
fi
{
  echo "created:   $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "git:       $(git rev-parse HEAD 2>/dev/null || echo unknown)"
  echo "migration: $(docker compose exec -T db psql -U "$user" -d "$db" -tAc 'select version_num from alembic_version' | tr -d '\r')"
} > "$dest/manifest.txt"
[ -s "$dest/db.dump" ] && [ -s "$dest/workspaces.tgz" ] || { echo "backup is empty: $dest"; exit 1; }

keep=$(envval BACKUP_KEEP 7)
# Portable (BSD and GNU): newest first, drop the first $keep.
old=$(ls -1d backups/[0-9]*-[0-9]* 2>/dev/null | sort -r | tail -n +"$((keep + 1))" || true)
for d in $old; do rm -rf "$d"; echo "removed old backup $d"; done
echo "done: $dest ($(du -sh "$dest" | cut -f1))"
