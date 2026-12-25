#!/usr/bin/env bash
# Start AI Ops Centre automatically when you log in to the Mac (launchd LaunchAgent).
#   ./scripts/install-autostart.sh install | uninstall | status
set -euo pipefail
cd "$(dirname "$0")/.."
label=com.aiops.centre
plist="$HOME/Library/LaunchAgents/${label}.plist"
repo=$(pwd)
case "${1:-status}" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
    cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${label}</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>${repo}/scripts/autostart.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>${HOME}/Library/Logs/aiops-centre.log</string>
  <key>StandardErrorPath</key><string>${HOME}/Library/Logs/aiops-centre.log</string>
</dict></plist>
PLIST
    launchctl bootout "gui/$(id -u)/${label}" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist"
    echo "Installed. AI Ops Centre will start at every login. Log: ~/Library/Logs/aiops-centre.log"
    ;;
  uninstall)
    launchctl bootout "gui/$(id -u)/${label}" 2>/dev/null || true
    rm -f "$plist"
    echo "Removed. (Containers keep restart: unless-stopped, so they still return when Docker starts.)"
    ;;
  status)
    if launchctl print "gui/$(id -u)/${label}" >/dev/null 2>&1; then echo "installed: $plist"; else echo "not installed"; fi
    ;;
  *) echo "usage: $0 install | uninstall | status"; exit 1;;
esac
