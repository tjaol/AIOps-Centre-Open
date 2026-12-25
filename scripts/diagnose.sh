#!/usr/bin/env bash
# One-click diagnosis: collect everything needed to see why the platform does not start
# or does not work, into one file with every secret from .env blanked out.
#   ./scripts/diagnose.sh          writes logs/diagnose-<time>.txt and prints its path
# Read-only: it changes nothing. first-run.sh and the .command launcher call it on failure.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs
out="logs/diagnose-$(date +%Y%m%d-%H%M%S).txt"
raw=$(mktemp); secrets=$(mktemp)
trap 'rm -f "$raw" "$secrets"' EXIT

# Every non-empty .env value whose key looks secret (tokens, keys, passwords, webhook URLs).
if [ -f .env ]; then
  grep -E '^[A-Za-z_][A-Za-z0-9_]*(TOKEN|KEY|PASSWORD|SECRET|WEBHOOK|DATABASE_URL)[A-Za-z0-9_]*=' .env \
    | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' | awk 'length($0) >= 4' > "$secrets" || true
fi

sec() { printf '\n===== %s =====\n' "$1"; }
{
  sec "时间 / 机器"
  date; uname -a
  sec "版本"
  git log --oneline -1 2>/dev/null || echo "（不是 git 仓库）"
  docker version --format 'docker client {{.Client.Version}} / engine {{.Server.Version}}' 2>&1
  docker compose version 2>&1
  docker info --format 'OS {{.OperatingSystem}} / {{.Architecture}} / CPUs {{.NCPU}} / Mem {{.MemTotal}}' 2>&1
  sec ".env 里有哪些设置（只列名字，不含值）"
  [ -f .env ] && grep -E '^[A-Za-z_][A-Za-z0-9_]*=' .env | sed -E 's/=(.+)$/=<已设置>/; s/=$/=<空>/' || echo "（没有 .env）"
  sec "容器状态"
  docker compose ps -a 2>&1
  sec "自检 doctor.sh"
  AIOPS_FIRST_RUN=1 ./scripts/doctor.sh 2>&1 | sed 's/\x1b\[[0-9;]*m//g'
  for svc in db api worker web; do
    sec "日志：${svc}（最后 80 行）"
    docker compose logs --no-color --tail=80 "$svc" 2>&1
  done
  sec "最近一次 first-run 输出（最后 60 行）"
  last=$(ls -1t logs/first-run-*.log 2>/dev/null | head -1)
  [ -n "$last" ] && { echo "$last"; tail -60 "$last" | sed 's/\x1b\[[0-9;]*m//g'; } || echo "（没有）"
} > "$raw" 2>&1

# Blank out each secret value wherever it appears (plain string match, not a regex).
awk 'FILENAME==ARGV[1] { if (length($0)) s[++n]=$0; next }
     { for (i=1;i<=n;i++) { while ((p=index($0,s[i]))>0) $0=substr($0,1,p-1) "***" substr($0,p+length(s[i])) } print }' \
  "$secrets" "$raw" > "$out"
chmod 600 "$out"
echo "诊断报告：$out"
echo "（.env 里的口令、密钥和通知地址都已替换成 ***，可以直接发给 Claude）"
