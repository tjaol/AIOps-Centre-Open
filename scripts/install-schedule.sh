#!/usr/bin/env bash
# Scheduled jobs on the Mac (ADR-047), off until you run this:
#   ./scripts/install-schedule.sh install [--backup-at 03:30] [--every 10]
#       daily ./scripts/backup.sh at the given time, and ./scripts/watchdog.sh every N minutes
#   ./scripts/install-schedule.sh install --no-backup     only the watchdog
#   ./scripts/install-schedule.sh uninstall | status
#   ./scripts/install-schedule.sh print [options]     show the launchd files without installing them
# Logs: ~/Library/Logs/aiops-backup.log, ~/Library/Logs/aiops-watchdog.log
set -euo pipefail
cd "$(dirname "$0")/.."
repo=$(pwd)
# Paths go into XML: escape the characters that would break it.
xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
repo_xml=$(xml "$repo"); home_xml=$(xml "$HOME")
agents="$HOME/Library/LaunchAgents"
backup_label=com.aiops.backup
watch_label=com.aiops.watchdog
action=${1:-status}; shift || true
backup_at=03:30; every=10; with_backup=true
while [ $# -gt 0 ]; do
  case "$1" in
    --backup-at) backup_at=$2; shift 2;;
    --every) every=$2; shift 2;;
    --no-backup) with_backup=false; shift;;
    *) echo "unknown option $1"; exit 1;;
  esac
done

plist() {  # label, script, schedule xml
  cat <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$1</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>${repo_xml}/scripts/$2</string></array>
  $3
  <key>StandardOutPath</key><string>${home_xml}/Library/Logs/$4.log</string>
  <key>StandardErrorPath</key><string>${home_xml}/Library/Logs/$4.log</string>
</dict></plist>
PLIST
}

load() { launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true; launchctl bootstrap "gui/$(id -u)" "$agents/$1.plist"; }
unload() { launchctl bootout "gui/$(id -u)/$1" 2>/dev/null || true; rm -f "$agents/$1.plist"; }

validate() {
  [[ "$backup_at" =~ ^([01]?[0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "--backup-at must be HH:MM"; exit 1; }
  [[ "$every" =~ ^[0-9]+$ ]] && [ "$every" -ge 2 ] && [ "$every" -le 1440 ] || { echo "--every must be 2..1440 minutes"; exit 1; }
}
backup_plist() {
  h=$((10#${backup_at%%:*})); m=$((10#${backup_at##*:}))
  plist "$backup_label" backup.sh \
    "<key>StartCalendarInterval</key><dict><key>Hour</key><integer>$h</integer><key>Minute</key><integer>$m</integer></dict>" \
    aiops-backup
}
watch_plist() {
  plist "$watch_label" watchdog.sh "<key>StartInterval</key><integer>$((every * 60))</integer><key>RunAtLoad</key><true/>" \
    aiops-watchdog
}

case "$action" in
  print)
    validate
    if $with_backup; then backup_plist; echo "---"; fi
    watch_plist
    ;;
  install)
    validate
    mkdir -p "$agents" "$HOME/Library/Logs"
    if $with_backup; then
      backup_plist > "$agents/$backup_label.plist"
      load "$backup_label"
      echo "backup:   every day at $backup_at (keeps BACKUP_KEEP, default 7). Log: ~/Library/Logs/aiops-backup.log"
    else
      unload "$backup_label"
    fi
    watch_plist > "$agents/$watch_label.plist"
    load "$watch_label"
    echo "watchdog: every $every min. Log: ~/Library/Logs/aiops-watchdog.log"
    grep -qE '^NOTIFY_WEBHOOK_URL=.+' .env 2>/dev/null \
      || echo "note: NOTIFY_WEBHOOK_URL is not set in .env, so the watchdog only writes its log"
    ;;
  uninstall)
    unload "$backup_label"; unload "$watch_label"; echo "removed both schedules"
    ;;
  status)
    for l in "$backup_label" "$watch_label"; do
      if launchctl print "gui/$(id -u)/$l" >/dev/null 2>&1; then echo "$l: installed"; else echo "$l: not installed"; fi
    done
    ;;
  *) echo "usage: $0 install|print [--backup-at HH:MM] [--every MIN] [--no-backup] | uninstall | status"; exit 1;;
esac
