#!/usr/bin/env bash
# The four Docker volumes that hold all the data (docker-compose.yml marks them external, so compose
# never deletes them, not even `docker compose down -v`).
#   ./scripts/volumes.sh ensure      create the ones that are missing (fresh install); safe to re-run
#   ./scripts/volumes.sh status      show them with their size on disk
#   ./scripts/volumes.sh delete      DANGER: delete them all (asks you to type DELETE). Used by `make reset`.
set -euo pipefail
cd "$(dirname "$0")/.."
vols=(aiops-centre_pgdata aiops-centre_workspaces aiops-centre_codex-home aiops-centre_claude-home)

case "${1:-status}" in
  ensure)
    # Safety: never start on a new empty database while an old one sits in a volume with another name.
    if ! docker volume inspect aiops-centre_pgdata >/dev/null 2>&1; then
      other=$(docker volume ls -q | grep -E '_pgdata$' || true)
      if [ -n "$other" ] && [ -z "${AIOPS_NEW_VOLUMES:-}" ]; then
        echo "没有找到 aiops-centre_pgdata，但有别的数据库卷：$other" >&2
        echo "为了不在空数据库上启动，已停止。把截图发给 Claude；确认要新建空库：AIOPS_NEW_VOLUMES=1 $0 ensure" >&2
        exit 1
      fi
    fi
    for v in ${vols[@]+"${vols[@]}"}; do
      docker volume inspect "$v" >/dev/null 2>&1 || { docker volume create "$v" >/dev/null; echo "created volume $v"; }
    done
    mkdir -p backups/auto projects
    # Linux: the api's app user (uid 10001) writes quick-start folders. Docker Desktop maps ownership itself.
    if [ "$(uname -s)" = Linux ]; then chmod a+rwx projects 2>/dev/null || true; fi
    # "Browse" for a project's folder (ADR-125): the api container sees HOST_BROWSE_DIR. Default: your user
    # folder (Git Bash on Windows: C:\Users\you). Kept when you set it yourself. LOCAL_PROJECTS_HOST_PATH is
    # the same path, for display.
    if [ -f .env ]; then
      browse=$( { grep -E '^HOST_BROWSE_DIR=' .env || true; } | tail -1 | cut -d= -f2-)
      if [ -z "$browse" ]; then
        browse=${USERPROFILE:-$HOME}
        command -v cygpath >/dev/null 2>&1 && browse=$(cygpath -w "$browse")
      fi
      # Quick start (ADR-126) makes project folders in ./projects; this is where that is on this computer.
      here=$(pwd -W 2>/dev/null || pwd)
      case "$here" in [A-Za-z]:/*) quick="$(printf '%s' "$here" | tr / '\\')\\projects";; *) quick="$here/projects";; esac
      tmp=$(mktemp)
      grep -v -E '^(HOST_BROWSE_DIR|LOCAL_PROJECTS_HOST_PATH|QUICK_PROJECTS_HOST_PATH)=' .env > "$tmp" || true
      printf 'HOST_BROWSE_DIR=%s\nLOCAL_PROJECTS_HOST_PATH=%s\nQUICK_PROJECTS_HOST_PATH=%s\n' "$browse" "$browse" "$quick" >> "$tmp"
      cat "$tmp" > .env && rm -f "$tmp"
    fi
    ;;
  status)
    for v in ${vols[@]+"${vols[@]}"}; do
      if docker volume inspect "$v" >/dev/null 2>&1; then echo "ok       $v"; else echo "MISSING  $v"; fi
    done
    docker system df -v 2>/dev/null | grep -E '^aiops-centre_' || true
    ;;
  delete)
    echo "这会永久删除数据库、所有项目仓库/工作区和 Agent 登录（${vols[*]-}）。"
    echo "删除前先做一次完整备份：./scripts/backup.sh --with-logins"
    read -r -p "确定请输入 DELETE: " answer
    [ "$answer" = DELETE ] || { echo "没有删除。"; exit 1; }
    docker compose down --remove-orphans
    docker volume rm ${vols[@]+"${vols[@]}"}
    ;;
  *) echo "usage: $0 ensure | status | delete"; exit 2 ;;
esac
