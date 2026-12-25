#!/usr/bin/env bash
# 在 Mac 的访达（Finder）里双击这个文件即可启动 AI Ops Centre（ADR-055）。
#   第一次（还没有 .env）：跑完整的 ./scripts/first-run.sh（检查环境 → 构建启动 → 自检 → Mock 回归）
#   以后：只跑 ./scripts/start.sh（几秒到几十秒），然后自动打开浏览器，登录口令已在剪贴板里
# 终端窗口可以直接关掉，平台在后台继续运行。停止用 ./scripts/stop.sh。
cd "$(dirname "$0")" || exit 1
first=""
if [ ! -f .env ]; then
  first=1
  ./scripts/first-run.sh
else
  ./scripts/start.sh
fi
status=$?
echo
if [ $status -eq 0 ]; then echo "完成。这个窗口可以关掉了。"
else
  echo "没有成功（看上面的说明）。修好后再双击一次即可。"
  # first-run.sh already wrote a report when it failed; start.sh did not, so write one here.
  if [ -z "$first" ] && docker info >/dev/null 2>&1; then ./scripts/diagnose.sh 2>&1 | head -2; fi
fi
read -r -n 1 -s -p "按任意键关闭窗口…" _ ; echo
exit $status
