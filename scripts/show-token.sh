#!/usr/bin/env bash
# Show the admin login token from .env and copy it to the clipboard where possible (ADR-128).
#   ./scripts/show-token.sh
# Works in Git Bash on Windows, macOS Terminal and Linux. It finds .env next to this script,
# so it can be run from any directory.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  echo "没有 .env：先运行 ./scripts/start.sh（它会生成 .env 和口令）。" >&2
  exit 1
fi
token=$(grep -E '^ADMIN_TOKEN=' .env | tail -1 | cut -d= -f2- | tr -d '\r\n"'"'"' ')
if [ -z "$token" ]; then
  echo ".env 里没有 ADMIN_TOKEN：删掉 .env 后重新运行 ./scripts/start.sh。" >&2
  exit 1
fi
copied=""
if command -v pbcopy >/dev/null 2>&1; then printf '%s' "$token" | pbcopy && copied=1
elif command -v clip.exe >/dev/null 2>&1; then printf '%s' "$token" | clip.exe && copied=1
elif command -v clip >/dev/null 2>&1; then printf '%s' "$token" | clip && copied=1
elif command -v xclip >/dev/null 2>&1; then printf '%s' "$token" | xclip -selection clipboard && copied=1
fi
echo "管理员口令（登录页粘贴这一串）："
echo "$token"
if [ -n "$copied" ]; then echo "已复制到剪贴板，直接在登录页粘贴即可。"; fi
