#!/usr/bin/env bash
# One watchdog pass (ADR-047). launchd runs it every few minutes once ./scripts/install-schedule.sh is used.
# 1. If Docker, the api or every worker is down, push "the platform is down" straight from the Mac
#    (the platform cannot push about itself when it is not running).
# 2. Otherwise ask the platform (python -m app.tools.watchdog) to push any problems from "needs attention".
# Pushes go to NOTIFY_WEBHOOK_URL in .env (Bark / Slack / Discord). Without it the result is only logged.
set -uo pipefail
cd "$(dirname "$0")/.."
envval() { v=$( { grep -E "^$1=" .env 2>/dev/null || true; } | tail -1 | cut -d= -f2-); echo "${v:-$2}"; }
export PATH="/usr/local/bin:/opt/homebrew/bin:$HOME/.orbstack/bin:$PATH"   # launchd starts with a bare PATH
stamp="$(date '+%Y-%m-%d %H:%M:%S')"
down_file=".watchdog-down"
repeat_seconds=$((6 * 3600))

push_down() {  # $1 = reason (plain ASCII/Chinese, no quotes)
  url=$(envval NOTIFY_WEBHOOK_URL "")
  now=$(date +%s); last=$(cat "$down_file" 2>/dev/null || echo 0)
  if [ $((now - last)) -lt $repeat_seconds ]; then echo "$stamp down ($1), already pushed"; return; fi
  echo "$stamp down: $1"
  if [ -n "$url" ]; then
    body="AI Ops Centre 停了：$1。在 Mac 上运行 ./scripts/start.sh，再看 ./scripts/doctor.sh"
    curl -fsS -m 10 -X POST -H 'Content-Type: application/json; charset=utf-8' \
      -d "{\"title\":\"AI Ops Centre 停了\",\"body\":\"$body\",\"text\":\"$body\",\"content\":\"$body\",\"group\":\"AI Ops Centre\"}" \
      "$url" >/dev/null && echo "$now" > "$down_file" || echo "$stamp push failed"
  else
    echo "NOTIFY_WEBHOOK_URL is not set: nothing pushed"
    echo "$now" > "$down_file"
  fi
}

if ! docker info >/dev/null 2>&1; then push_down "Docker 没有运行"; exit 0; fi
running=$(docker compose ps --status running --services 2>/dev/null)
echo "$running" | grep -qx api || { push_down "api 容器没有运行"; exit 0; }
echo "$running" | grep -qx worker || { push_down "所有 worker 容器都没有运行"; exit 0; }
port=$(envval WEB_PORT 8080)
curl -fsS -m 10 "http://127.0.0.1:${port}/api/v1/health" >/dev/null || { push_down "网页或接口没有响应"; exit 0; }
rm -f "$down_file"
echo "$stamp up"
docker compose exec -T api python -m app.tools.watchdog
