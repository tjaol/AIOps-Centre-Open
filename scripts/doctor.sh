#!/usr/bin/env bash
# Self-check for the Mac (or any Docker host). Read-only: it changes nothing.
#   ./scripts/doctor.sh
# Each line is OK / WARN / FAIL with what to do. Exit code 1 if anything FAILs.
set -uo pipefail
cd "$(dirname "$0")/.."

fails=0; warns=0
ok()   { printf '  \033[32mOK  \033[0m %s\n' "$1"; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$1"; [ -n "${2:-}" ] && printf '       → %s\n' "$2"; warns=$((warns+1)); }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$1"; [ -n "${2:-}" ] && printf '       → %s\n' "$2"; fails=$((fails+1)); }
section() { printf '\n\033[1m%s\033[0m\n' "$1"; }
envval() { [ -f .env ] && grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }

section "1. 机器和 Docker"
ok "系统: $(uname -s) $(uname -m)"
if ! command -v docker >/dev/null 2>&1; then
  fail "没有 docker 命令" "安装 Docker Desktop 或 OrbStack"; echo; exit 1
fi
if ! docker info >/dev/null 2>&1; then
  fail "Docker 没在运行" "打开 Docker Desktop 或 OrbStack 后再试"; echo; exit 1
fi
ok "Docker 运行中: $(docker info --format '{{.OperatingSystem}} / server {{.ServerVersion}} / {{.Architecture}}' 2>/dev/null)"
engine=$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)
if [ "${engine%%.*}" -ge 25 ] 2>/dev/null; then ok "Docker Engine ${engine}（25 以上，启动时健康检查每秒一次）"
else warn "Docker Engine ${engine:-未知} 低于 25：能用，但每次启动会慢 10–20 秒（健康检查的 start_interval 不生效）" "把 OrbStack / Docker Desktop 升级到最新版"; fi
if docker compose version >/dev/null 2>&1; then ok "$(docker compose version | head -1)"; else fail "没有 docker compose v2" "升级 Docker Desktop / OrbStack"; fi
mem=$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)
if [ "${mem:-0}" -ge 4000000000 ] 2>/dev/null; then ok "Docker 可用内存 $((mem/1024/1024/1024)) GB"
else warn "Docker 可用内存只有 $((${mem:-0}/1024/1024)) MB" "在 Docker Desktop 设置里给 4 GB 以上"; fi
free_kb=$(df -k . | awk 'NR==2{print $4}')
if [ "${free_kb:-0}" -ge 10485760 ]; then ok "磁盘剩余 $((free_kb/1024/1024)) GB"; else warn "磁盘剩余不足 10 GB" "镜像约 2 GB，工作区会持续增长"; fi

section "2. 配置 (.env)"
if [ ! -f .env ]; then
  fail ".env 不存在" "运行 ./scripts/start.sh 自动生成"
else
  perm=$(stat -c '%a' .env 2>/dev/null || stat -f '%Lp' .env 2>/dev/null)
  [ "$perm" = "600" ] && ok ".env 权限 600" || warn ".env 权限是 $perm" "chmod 600 .env（里面有登录密钥）"
  tok=$(envval ADMIN_TOKEN)
  if [ -z "$tok" ] || [ "$tok" = "change-me-to-a-long-random-string" ]; then fail "ADMIN_TOKEN 是默认值" "删掉 .env 后重新运行 ./scripts/start.sh，或手动改成随机长字符串"
  else ok "ADMIN_TOKEN 已设置（${#tok} 位）"; fi
  [ "$(envval POSTGRES_PASSWORD)" = "aiops" ] && warn "数据库密码还是默认的 aiops" "只在本机可访问，风险低；新装时 start.sh 会生成随机密码" || ok "数据库密码不是默认值"
  fb=$(envval REAL_AGENT_FALLBACK); ok "REAL_AGENT_FALLBACK=${fb:-mock}（不可用时 ${fb:-mock}）"
  if [ -n "$(envval NOTIFY_WEBHOOK_URL)" ]; then ok "手机通知已设置（NOTIFY_WEBHOOK_URL）"
  else warn "没有设置手机通知：工具审批等你时不会提醒你" "在 .env 里设 NOTIFY_WEBHOOK_URL（例如 Bark: https://api.day.app/你的key），然后 docker compose up -d"; fi
  obs="$(envval OBSERVER_TOKEN)"
  if [ -n "$obs" ] && [ "${#obs}" -lt 16 ]; then
    warn "OBSERVER_TOKEN 少于 16 个字符，只读登录不会生效" "用 openssl rand -hex 24 生成一个，写进 .env，然后 docker compose up -d"
  fi
  lc=$(envval DAILY_TOKEN_LIMIT_CLAUDE_CODE); lx=$(envval DAILY_TOKEN_LIMIT_CODEX); lu=$(envval DAILY_COST_LIMIT_USD)
  if [ "${lc:-0}" = "0" ] && [ "${lx:-0}" = "0" ] && [ "${lu:-0}" = "0" ]; then
    warn "没有设置用量上限（无人值守时 Agent 可以一直跑）" "在 .env 里设 DAILY_TOKEN_LIMIT_CLAUDE_CODE / DAILY_TOKEN_LIMIT_CODEX / DAILY_COST_LIMIT_USD，然后 docker compose up -d"
  else ok "用量上限: claude_code ${lc:-0} tokens, codex ${lx:-0} tokens, \$${lu:-0}/24h（0 = 不限）"; fi
fi

section "3. 服务"
running=$(docker compose ps --status running --services 2>/dev/null | sort | tr '\n' ' ')
for svc in db api worker web; do
  case " $running " in *" $svc "*) ok "$svc 在运行";; *) fail "$svc 没在运行" "./scripts/start.sh，然后 docker compose logs $svc";; esac
done
nworkers=$(docker compose ps --status running -q worker 2>/dev/null | wc -l | tr -d ' ')
[ "${nworkers:-0}" -ge 3 ] && ok "worker 数量: $nworkers" || warn "worker 只有 ${nworkers:-0} 个" "要让 Claude A、Claude B 和 Codex 同时干活，在 .env 设 WORKER_REPLICAS=4 后重启"
port=$(envval WEB_PORT); port=${port:-8080}
if curl -fsS "http://127.0.0.1:${port}/api/v1/health" >/dev/null 2>&1; then ok "网页和 API 可访问: http://127.0.0.1:${port}"
else fail "http://127.0.0.1:${port} 打不开" "docker compose logs web api"; fi

if case " $running " in *" worker "*) true;; *) false;; esac; then
  section "4. Worker 沙箱"
  if docker compose exec -T worker python -c "from app.services.testing import sandbox_works; import sys; sys.exit(0 if sandbox_works() else 1)" >/dev/null 2>&1; then
    ok "平台测试沙箱（bubblewrap）可用"
  else
    err=$(docker compose exec -T worker bwrap --ro-bind / / --dev /dev --proc /proc --unshare-all --die-with-parent true 2>&1 | head -2 | tr '\n' ' ')
    fail "bubblewrap 在 worker 里不能用: ${err:-未知错误}" "确认 docker-compose.yml 里 worker 的 security_opt 有 seccomp=unconfined、systempaths=unconfined、apparmor=unconfined；OrbStack/Docker Desktop 需较新版本"
  fi
  if docker compose exec -T worker sh -c 'd=$(mktemp -d) && cd "$d" && codex sandbox -c sandbox_mode=\"workspace-write\" -- sh -c "echo ok > f" >/dev/null 2>&1 && test -f f'; then
    ok "Codex 沙箱可用（只写工作区）"
  else
    err=$(docker compose exec -T worker sh -c 'cd "$(mktemp -d)" && codex sandbox -c sandbox_mode=\"workspace-write\" -- true' 2>&1 | tail -2 | tr '\n' ' ')
    fail "Codex 沙箱不能用: ${err:-未知错误}" "同上，检查 worker 的 security_opt"
  fi
  if docker compose exec -T worker sh -c 'command -v bwrap >/dev/null && command -v socat >/dev/null'; then ok "Claude Code 沙箱依赖（bwrap、socat）已安装"; else fail "缺 bwrap/socat" "重新构建镜像: docker compose build api"; fi
  docker compose exec -T worker sh -c 'echo "  OK   Codex CLI: $(codex --version 2>/dev/null)"; echo "  OK   Claude Agent SDK: $(python -c "import claude_agent_sdk as c; print(c.__version__)")"'

  section "5. Agent 登录"
  if [ -n "$(envval CLAUDE_CODE_OAUTH_TOKEN)" ] || [ -n "$(envval ANTHROPIC_API_KEY)" ]; then ok "Claude A 窗口凭据已写入 .env"
  else warn "Claude A 窗口还没登录" "./scripts/agent-login.sh claude"; fi
  if [ -n "$(envval CLAUDE_CODE_OAUTH_TOKEN_B)" ]; then ok "Claude B 窗口（第二个账号）已写入 .env"
  else warn "Claude B 窗口（第二个账号，可选）还没登录" "./scripts/agent-login.sh claude-b"; fi
  if docker compose exec -T worker codex login status >/dev/null 2>&1; then ok "Codex 已登录（$(docker compose exec -T worker codex login status 2>&1 | head -1)）"
  else warn "Codex 还没登录" "./scripts/agent-login.sh codex"; fi

  section "6. 平台里的 Agent 状态"
  docker compose exec -T api python -m app.tools.agent_status || warn "读取 Agent 状态失败" "docker compose logs api"
fi

if [ "$(uname -s)" = "Darwin" ]; then
  section "7. 开机自启"
  if launchctl print "gui/$(id -u)/com.aiops.centre" >/dev/null 2>&1; then ok "已安装 launchd 自启"
  else warn "没装开机自启" "./scripts/install-autostart.sh install（可选）"; fi
fi

echo
if [ "$fails" -gt 0 ]; then
  printf '\033[31m%d 项失败\033[0m，%d 项提醒。按上面的 → 处理后再跑一次。\n' "$fails" "$warns"
  echo "自己看不明白：./scripts/diagnose.sh 生成一份去掉密钥的诊断报告，发给 Claude。"
  exit 1
fi
if [ -n "${AIOPS_FIRST_RUN:-}" ]; then printf '\033[32m全部通过\033[0m（%d 项提醒）。\n' "$warns"
else printf '\033[32m全部通过\033[0m（%d 项提醒）。下一步：./scripts/smoke-real-agents.sh\n' "$warns"; fi
