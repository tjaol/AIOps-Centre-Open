#!/bin/sh
# Runs INSIDE the db-backup container (postgres:16-alpine, see docker-compose.yml). Dumps the database
# into /backups = ./backups/auto on the host, as db-<UTC time>-<label>.dump (pg_dump custom format).
#   sh db-autobackup.sh loop               what the container runs: an "auto" dump whenever the newest one
#                                          is older than BACKUP_INTERVAL_HOURS (checked every 10 minutes,
#                                          so a laptop that slept catches up when it wakes)
#   sh db-autobackup.sh once [LABEL]       one dump now (scripts/start.sh and rebuild.ps1 use "pre-rebuild")
# Keeps the newest BACKUP_AUTO_KEEP "auto" dumps and BACKUP_PRE_REBUILD_KEEP of every other label.
# Restore one: ./scripts/restore.sh backups/auto/<file>.dump --yes  (or scripts/restore-db.ps1 on Windows)
# Connection: PGHOST / PGUSER / PGPASSWORD / PGDATABASE from the compose file.
set -u
dir=/backups
hours=${BACKUP_INTERVAL_HOURS:-24}
umask 077

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%SZ') $*"; }

prune() {  # prune LABEL KEEP
  ls -1 "$dir"/db-*-"$1".dump 2>/dev/null | sort -r | tail -n +"$(($2 + 1))" | while read -r old; do
    rm -f "$old" && log "removed old backup $(basename "$old")"
  done
}

dump() {  # dump LABEL -> 0 on success
  label=${1:-auto}
  f="$dir/db-$(date -u +%Y%m%d-%H%M%SZ)-$label.dump"
  if ! pg_dump -Fc -f "$f.part"; then rm -f "$f.part"; log "backup FAILED (pg_dump)"; return 1; fi
  # A dump pg_restore cannot list is not a backup.
  if ! pg_restore -l "$f.part" >/dev/null 2>&1; then rm -f "$f.part"; log "backup FAILED (unreadable dump)"; return 1; fi
  mv "$f.part" "$f"
  log "backup ok: $(basename "$f") ($(du -h "$f" | cut -f1))"
  if [ "$label" = auto ]; then prune auto "${BACKUP_AUTO_KEEP:-14}"; else prune "$label" "${BACKUP_PRE_REBUILD_KEEP:-10}"; fi
  return 0
}

mkdir -p "$dir"
case "${1:-loop}" in
  once)
    dump "${2:-manual}"
    ;;
  loop)
    log "automatic backup every ${hours}h into ./backups/auto"
    while true; do
      # find -mmin: is there an "auto" dump newer than the interval?
      if ! find "$dir" -maxdepth 1 -name 'db-*-auto.dump' -mmin "-$((hours * 60))" | grep -q .; then
        dump auto || true   # db restarting: try again on the next pass
      fi
      sleep 600
    done
    ;;
  *) echo "usage: $0 loop | once [LABEL]"; exit 2 ;;
esac
