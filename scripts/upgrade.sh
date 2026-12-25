#!/usr/bin/env bash
# Upgrade to the latest main (ADR-041): back up, pull, rebuild, migrate, check.
#   ./scripts/upgrade.sh
# If anything goes wrong it prints how to go back to the previous version and backup.
set -euo pipefail
cd "$(dirname "$0")/.."
t_all=$(date +%s); t_step=$t_all
# step NAME: print how long the step just finished took (ADR-055 style timings)
step() { local now; now=$(date +%s); echo "  ✓ $1（$((now - t_step))s）"; t_step=$now; }
[ -z "$(git status --porcelain --untracked-files=no)" ] || { echo "local changes in the repo; commit or stash them first"; exit 1; }
before=$(git rev-parse HEAD)
./scripts/backup.sh
backup=$(ls -1d backups/[0-9]*-[0-9]* | sort | tail -1)
step "备份"
git pull --ff-only
step "拉取代码"
after=$(git rev-parse HEAD)
if [ "$before" = "$after" ]; then echo "already up to date ($after)"; exit 0; fi
echo "upgrading $before -> $after"
rollback() {
  echo
  echo "Upgrade failed. To go back:"
  echo "  git checkout $before && docker compose up -d --build && ./scripts/restore.sh $backup --yes"
  echo "Diagnosis report (secrets removed): ./scripts/diagnose.sh"
}
trap rollback ERR
docker compose up -d --build   # the api container runs the database migrations when it starts
step "构建并重启"
./scripts/doctor.sh
step "自检"
trap - ERR
echo "upgraded to $after in $(( $(date +%s) - t_all ))s (backup: $backup)"
echo "optional: ./scripts/regression.sh   (Mock end-to-end check, free)"
