#!/usr/bin/env bash
# Restore a backup made by ./scripts/backup.sh (ADR-041). REPLACES the current database and workspaces.
#   ./scripts/restore.sh backups/20261106-120000 --yes
# Stops the api and workers, restores, starts everything again. The db container must be running.
#   ./scripts/restore.sh backups/auto/db-20261205-030000Z-auto.dump --yes
#       database only, from an automatic backup (db-backup container) or any pg_dump -Fc file
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: keep container paths as they are
envval() { v=$( { grep -E "^$1=" .env 2>/dev/null || true; } | tail -1 | cut -d= -f2-); echo "${v:-$2}"; }
src="${1:-}"
wait_healthy() {
  local port; port=$(envval WEB_PORT 8080)
  for _ in $(seq 1 60); do
    curl -fsS "http://127.0.0.1:${port}/api/v1/health" >/dev/null 2>&1 && { echo "restored from $src"; return 0; }
    sleep 2
  done
  echo "the platform did not become healthy; see: docker compose logs api"; return 1
}

if [ -f "$src" ] && [ "${src%.dump}" != "$src" ]; then   # a single database dump
  [ "${2:-}" = "--yes" ] || { echo "This replaces the current database with $src (workspaces are not touched)."
                              echo "Run again with --yes to continue."; exit 1; }
  user=$(envval POSTGRES_USER aiops); db=$(envval POSTGRES_DB aiops)
  echo "stopping api, workers and web"
  docker compose stop api worker web
  docker compose up -d db db-backup
  echo "restoring the database from $src"
  case "$src" in
    backups/auto/*|./backups/auto/*)
      # Read inside the db-backup container: on Linux its files belong to the container's root user.
      docker compose exec -T db-backup pg_restore -d "$db" --clean --if-exists --no-owner "/backups/$(basename "$src")" ;;
    *)
      docker compose exec -T db pg_restore -U "$user" -d "$db" --clean --if-exists --no-owner < "$src" ;;
  esac
  docker compose up -d
  wait_healthy; exit $?
fi

[ -n "$src" ] && [ -f "$src/db.dump" ] && [ -f "$src/workspaces.tgz" ] || {
  echo "usage: $0 backups/<date-time> --yes   (needs db.dump and workspaces.tgz)"; echo "   or: $0 backups/auto/<file>.dump --yes   (database only)"; exit 1; }
[ "${2:-}" = "--yes" ] || { echo "This replaces the current database and workspaces with $src."
                            echo "Run again with --yes to continue."; exit 1; }
user=$(envval POSTGRES_USER aiops); db=$(envval POSTGRES_DB aiops)
cat "$src/manifest.txt" 2>/dev/null || true

echo "stopping api, workers and web"
docker compose stop api worker web
docker compose up -d db
echo "restoring the database"
docker compose exec -T db pg_restore -U "$user" -d "$db" --clean --if-exists --no-owner < "$src/db.dump"
echo "restoring workspaces"
# Snapshots for reviewers and chats are read-only folders (gitrepo.export_snapshot): nothing in them can be removed
# until their folders are writable again.
docker compose run --rm -T --no-deps --entrypoint sh api \
  -c 'find /workspaces -mindepth 1 -type d ! -perm -u+w -exec chmod u+w {} + &&
      find /workspaces -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -C /workspaces -xzf -' < "$src/workspaces.tgz"
if [ -f "$src/logins.tgz" ]; then
  echo "restoring agent logins"
  docker compose run --rm -T --no-deps --entrypoint sh api -c 'tar -C /home/app -xzf -' < "$src/logins.tgz"
fi
docker compose up -d
wait_healthy
