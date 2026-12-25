#!/usr/bin/env bash
# 第一次在 Mac 上跑，用这一条命令（ADR-049）：环境检查 → 启动 → 自检 → Mock 回归 →（可选）真实 Agent 冒烟。
#
#   ./scripts/first-run.sh                    前四步；两个 Agent 都登录好时会问你要不要跑冒烟测试
#   ./scripts/first-run.sh --smoke            登录好就直接跑真实冒烟测试（会消耗少量额度）
#   ./scripts/first-run.sh --smoke --approve  同上，并自动批准、检查合并
#   ./scripts/first-run.sh --no-smoke         只跑前四步，不问、不花额度（CI 用这个）
#
# 哪一步失败就停在哪一步，打印中文原因和下一步该做什么。重跑是安全的：已经在跑的服务不会被清掉。
# 全部输出另存在 logs/first-run-<时间>.log（不含登录口令），有问题时把这个文件发给 Claude。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

smoke=ask; approve=""
for arg in "$@"; do
  case "$arg" in
    --smoke) smoke=yes ;;
    --no-smoke) smoke=no ;;
    --approve) approve=--approve ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "不认识的参数: ${arg}（./scripts/first-run.sh --help 看用法）" >&2; exit 2 ;;
  esac
done

mkdir -p logs
log="logs/first-run-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$log") 2>&1

bold() { printf '\n\033[1m%s\033[0m\n' "$1"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$1"; }
note() { printf '  · %s\n' "$1"; }
envval() { [ -f .env ] && grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }
results=()
t_all=$(date +%s); t_step=$t_all
took() { local now; now=$(date +%s); TOOK="（$((now - t_step))s）"; t_step=$now; }
# stop STEP REASON NEXT...  print why it failed and what to do, then exit 1
stop() {
  local step=$1 reason=$2; shift 2
  results+=("✗ $step")
  printf '\n\033[31m✗ 第 %s 失败\033[0m\n  原因：%s\n  下一步：\n' "$step" "$reason"
  for line in "$@"; do printf '    - %s\n' "$line"; done
  printf '\n  修好后重跑 ./scripts/first-run.sh 即可（会从头检查，已在跑的不受影响）。\n'
  printf '  完整输出已保存：%s（不含登录口令，可以直接发给 Claude）\n' "$log"
  if docker info >/dev/null 2>&1; then
    printf '\n  正在生成诊断报告（容器状态、自检、各服务最后的日志，密钥已去掉）…\n  '
    ./scripts/diagnose.sh 2>&1 | head -1
  fi
  exit 1
}

bold "第 1/5 步：检查这台机器"
command -v docker >/dev/null 2>&1 || stop "1 步（环境）" "没有 docker 命令。" \
  "安装 OrbStack（https://orbstack.dev，推荐）或 Docker Desktop" "装好后打开它一次，再重跑"
docker info >/dev/null 2>&1 || stop "1 步（环境）" "Docker 没在运行。" \
  "打开 OrbStack 或 Docker Desktop，等菜单栏图标不再转圈" "再重跑"
docker compose version >/dev/null 2>&1 || stop "1 步（环境）" "没有 docker compose v2。" \
  "把 OrbStack / Docker Desktop 升级到最新版"
ok "Docker 在运行（$(docker info --format '{{.OperatingSystem}} / {{.Architecture}}' 2>/dev/null)）"
engine=$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)
[ "${engine%%.*}" -ge 25 ] 2>/dev/null \
  || note "Docker Engine ${engine:-未知} 低于 25：能用，但每次启动会慢 10–20 秒；有空把 OrbStack / Docker Desktop 升级到最新版"
port=$(envval WEB_PORT); port=${port:-8080}
if curl -fsS "http://127.0.0.1:${port}/api/v1/health" >/dev/null 2>&1; then
  ok "平台已经在 ${port} 端口运行，会原地更新"
elif [ ! -f .env ]; then
  ok "第一次运行：端口被占用时会自动换一个空闲的（8080 → 8081 …）"
elif command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
  who=$(lsof -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | awk 'NR==2{print $1" (pid "$2")"}')
  stop "1 步（环境）" "${port} 端口被别的程序占用：${who}。" \
    "关掉那个程序，或者在 .env 里加一行 WEB_PORT=8090（没有 .env 就先 cp .env.example .env）" "再重跑"
else
  ok "${port} 端口空闲"
fi
free_kb=$(df -k . | awk 'NR==2{print $4}')
if [ "${free_kb:-0}" -lt 5242880 ]; then
  stop "1 步（环境）" "磁盘剩余不到 5 GB，镜像构建会失败。" "清理磁盘（或 docker system prune）后重跑"
fi
ok "磁盘剩余 $((free_kb/1024/1024)) GB"
took; results+=("✓ 1 环境 $TOOK")

bold "第 2/5 步：启动平台（第一次要下载并构建镜像，约 5–10 分钟；以后几秒到几十秒）"
if ! AIOPS_HIDE_TOKEN=1 ./scripts/start.sh; then
  stop "2 步（启动）" "./scripts/start.sh 没有成功，看上面最后几行报错。" \
    "如果报错里有 pull / download / timeout：网络问题，换个网络或开代理后重跑" \
    "如果是 API 一直不健康：docker compose logs --tail=80 api" \
    "如果是数据库：docker compose logs --tail=80 db"
fi
port=$(envval WEB_PORT); port=${port:-8080}
took; results+=("✓ 2 启动 $TOOK")

bold "第 3/5 步：自检（./scripts/doctor.sh）"
if ! AIOPS_FIRST_RUN=1 ./scripts/doctor.sh; then
  stop "3 步（自检）" "自检里有 FAIL 项（上面红色的行）。" \
    "按每个 FAIL 下面 → 的提示处理" "WARN（黄色）只是提醒，不影响继续"
fi
took; results+=("✓ 3 自检 $TOOK")

bold "第 4/5 步：Mock 回归（6 个流程，只用模拟 Agent，不花钱，约 1 分钟）"
if ! ./scripts/regression.sh; then
  stop "4 步（Mock 回归）" "有流程没有跑通（上面标 FAIL 的行）。平台本身有问题，先别接真实 Agent。" \
    "看 worker 日志：docker compose logs --tail=120 worker" \
    "网页上打开名字是 regression-… 的项目，看失败任务的 Run 日志" \
    "把 $log 发给 Claude"
fi
took; results+=("✓ 4 Mock 回归 $TOOK")

bold "第 5/5 步：真实 Agent"
claude_ok=""; codex_ok=""
{ [ -n "$(envval CLAUDE_CODE_OAUTH_TOKEN)" ] || [ -n "$(envval ANTHROPIC_API_KEY)" ]; } && claude_ok=1
docker compose exec -T worker codex login status >/dev/null 2>&1 && codex_ok=1
[ -n "$claude_ok" ] && ok "Claude A 窗口已登录" || note "Claude A 窗口还没登录：./scripts/agent-login.sh claude"
if [ -n "$(envval CLAUDE_CODE_OAUTH_TOKEN_B)" ]; then ok "Claude B 窗口已登录（第二个 Claude 账号，可选）"
else note "Claude B 窗口（第二个 Claude 账号，可选）：./scripts/agent-login.sh claude-b"; fi
[ -n "$codex_ok" ] && ok "Codex 已登录" || note "Codex 还没登录：./scripts/agent-login.sh codex"
run_smoke=""
if [ -z "$claude_ok" ] || [ -z "$codex_ok" ]; then
  results+=("… 5 真实 Agent：先登录")
  note "登录完再跑一次 ./scripts/first-run.sh --smoke（前四步很快会过）"
elif [ "$smoke" = yes ]; then
  run_smoke=1
elif [ "$smoke" = ask ] && [ -t 0 ]; then
  read -r -p "  两个 Agent 都登录了。现在跑真实冒烟测试吗？约 5–10 分钟，消耗少量额度 [y/N] " answer
  case "$answer" in y|Y|yes) run_smoke=1 ;; esac
fi
if [ -n "$run_smoke" ]; then
  if ! ./scripts/smoke-real-agents.sh $approve; then
    stop "5 步（真实冒烟）" "真实 Agent 没有跑通（上面标 FAIL 的行）。" \
      "如果是\"不可用\"或\"降级为 MOCK\"：./scripts/agent-login.sh status，按提示重新登录" \
      "如果卡在等待：网页的审批中心可能有 Agent 在等你批准工具调用" \
      "把 $log 发给 Claude"
  fi
  took; results+=("✓ 5 真实冒烟 $TOOK")
elif [ -n "$claude_ok" ] && [ -n "$codex_ok" ]; then
  results+=("… 5 真实冒烟：没跑")
  note "想跑时：./scripts/first-run.sh --smoke"
fi

bold "结果"
for r in ${results[@]+"${results[@]}"}; do printf '  %s\n' "$r"; done
echo
echo "  网页：http://127.0.0.1:${port}"
if command -v pbcopy >/dev/null 2>&1; then
  envval ADMIN_TOKEN | tr -d '\n' | pbcopy
  echo "  登录口令已复制到剪贴板，在登录页直接粘贴。"
else
  echo "  登录口令：grep ADMIN_TOKEN .env | cut -d= -f2"
fi
echo "  总用时：$(( $(date +%s) - t_all )) 秒"
echo "  这次的完整输出：$log"
echo "  以后启动：双击「启动 AI Ops Centre.command」或 ./scripts/start.sh"
if [ "$(uname -s)" = Darwin ] && [ -z "${CI:-}" ] && command -v open >/dev/null 2>&1; then open "http://127.0.0.1:${port}"; fi
