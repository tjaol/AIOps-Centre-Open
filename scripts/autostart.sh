#!/usr/bin/env bash
# Started by launchd at login (see scripts/install-autostart.sh). Makes sure Docker is running,
# then brings the stack up. Log: ~/Library/Logs/aiops-centre.log
set -uo pipefail
cd "$(dirname "$0")/.."
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.orbstack/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
echo "$(date '+%F %T') autostart"
if ! docker info >/dev/null 2>&1; then
  if [ -d /Applications/OrbStack.app ]; then open -ga OrbStack; elif [ -d /Applications/Docker.app ]; then open -ga Docker; fi
  for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 5; done
fi
if ! docker info >/dev/null 2>&1; then echo "Docker did not start within 5 minutes"; exit 1; fi
docker compose up -d && echo "$(date '+%F %T') stack is up"
