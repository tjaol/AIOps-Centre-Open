#!/usr/bin/env bash
# AI Ops Centre：把这台 Mac / Linux 接入平台的「算力」（ADR-201）。由平台「算力」页的一行命令下载运行：
#   curl -fsSL <平台地址>/api/m/<接入码> | bash
# 接法 ssh：打开这台机器的 SSH，装上平台的公钥（只能从 Tailscale 地址用），把机器信息报给平台。
# 接法 agent：装一个小代理（~/.aiops-machine-agent），开机 / 登录后自动运行，主动连回平台，机器上不开端口。
# 可以重复运行：同名机器会更新，旧的平台公钥会被替换。
set -euo pipefail
URL='@@AIOPS_URL@@'
CODE='@@AIOPS_CODE@@'
PUBKEY='@@AIOPS_PUBKEY@@'
CONNECTION='@@AIOPS_CONNECTION@@'
NAME='@@AIOPS_NAME@@'
DIR="${HOME}/.aiops-machine-agent"

say() { printf '\033[1;36m[AI Ops]\033[0m %s\n' "$*"; }
ok() { printf '\033[1;32m[AI Ops] %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m[AI Ops] %s\033[0m\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin) KIND=macos ;;
  Linux) KIND=linux ;;
  *) die "不支持这个系统：$(uname -s)（Windows 请用平台上给的 PowerShell 命令）" ;;
esac
if [ "$(id -u)" = 0 ]; then
  # A Linux server where the owner works as root: SSH can log in as root with the platform's key. The machine agent
  # runs as a user service, so it still needs a normal user.
  if [ "${KIND}" = linux ] && [ "${CONNECTION}" = ssh ]; then
    say "以 root 运行：平台会用 root 登录这台机器（只用平台的密钥，只走 Tailscale）。"
    command -v sudo >/dev/null 2>&1 || sudo() { "$@"; }
  else
    die "请用你平时的用户运行（不要 sudo），需要管理员权限的步骤会单独问你密码。"
  fi
fi
say "接入这台机器：$(hostname)（${KIND}，接法 ${CONNECTION}）"

# The platform is only reached over Tailscale: never through an http(s)_proxy set on this machine.
export no_proxy="${no_proxy:-},.ts.net" NO_PROXY="${NO_PROXY:-},.ts.net"

# ---------- 1. Tailscale：平台只通过你自己的 Tailscale 网络连这台机器 ----------
TS=""
if command -v tailscale >/dev/null 2>&1; then TS=$(command -v tailscale)
elif [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]; then TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
fi
if [ -z "${TS}" ]; then
  if [ "${KIND}" = macos ]; then
    die "这台 Mac 还没装 Tailscale：从 App Store 或 https://tailscale.com/download/mac 安装，用和电脑同一个账号登录，再运行一次这条命令。"
  fi
  say "这台机器还没装 Tailscale，现在安装（官方脚本，需要 sudo 密码）……"
  curl -fsSL https://tailscale.com/install.sh | sh
  TS=$(command -v tailscale) || die "Tailscale 没装上，请按 https://tailscale.com/download/linux 手动安装后再运行。"
fi
TS_IP=$("${TS}" ip -4 2>/dev/null | head -1 || true)
if [ -z "${TS_IP}" ] && [ "${KIND}" = linux ]; then
  say "Tailscale 还没登录：现在登录（会给你一个网址，用和电脑同一个账号登录）"
  sudo "${TS}" up || true
  TS_IP=$("${TS}" ip -4 2>/dev/null | head -1 || true)
fi
[ -n "${TS_IP}" ] || die "Tailscale 没有登录：Mac 上点菜单栏的 Tailscale 图标登录（和电脑同一个账号），再运行一次。"
TS_DNS=$("${TS}" status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)
say "Tailscale 地址：${TS_IP} ${TS_DNS:+(${TS_DNS})}"

curl -fsS --noproxy "*" -o /dev/null --max-time 15 "${URL}/api/v1/health" \
  || die "从这台机器打不开平台 ${URL}：确认装平台的电脑开着、两台都连着 Tailscale。"

command -v python3 >/dev/null 2>&1 && python3 -c 'import json, ssl' 2>/dev/null \
  || die "这台机器没有可用的 python3。Mac：在终端运行 xcode-select --install 装好命令行工具；Linux：sudo apt install python3。装好再运行一次。"

# ---------- 机器信息 ----------
GPU=""; CPU=""; MEM=""
if command -v nvidia-smi >/dev/null 2>&1; then
  GPU=$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | paste -sd ';' - || true)
fi
if [ "${KIND}" = macos ]; then
  CPU=$(sysctl -n machdep.cpu.brand_string 2>/dev/null || true)
  MEM="$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1073741824 )) GB"
  case "${CPU}" in Apple*) GPU=${GPU:-${CPU}} ;; esac
  OSV="macOS $(sw_vers -productVersion 2>/dev/null || true)"
else
  CPU=$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^ *//' || true)
  MEM="$(( $(grep -m1 MemTotal /proc/meminfo | awk '{print $2}') / 1048576 )) GB"
  OSV=$( (. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME}") || uname -sr)
fi
USER_SHELL=$(basename "${SHELL:-/bin/bash}")

# ---------- 2a. 接法 ssh ----------
HOST_KEY=""
if [ "${CONNECTION}" = ssh ]; then
  if [ "${KIND}" = macos ]; then
    if ! nc -z -G 2 127.0.0.1 22 >/dev/null 2>&1; then
      say "打开「远程登录」（SSH），需要你的开机密码："
      sudo launchctl load -w /System/Library/LaunchDaemons/ssh.plist 2>/dev/null \
        || sudo systemsetup -f -setremotelogin on 2>/dev/null || true
      for _ in $(seq 1 5); do nc -z -G 2 127.0.0.1 22 >/dev/null 2>&1 && break; sleep 1; done
      if ! nc -z -G 2 127.0.0.1 22 >/dev/null 2>&1; then
        say "请在弹出的「系统设置 → 通用 → 共享」里打开「远程登录」，打开后这里会自动继续（最多等 3 分钟）。"
        open "x-apple.systempreferences:com.apple.Sharing-Settings.extension" 2>/dev/null || true
        for _ in $(seq 1 90); do nc -z -G 2 127.0.0.1 22 >/dev/null 2>&1 && break; sleep 2; done
        nc -z -G 2 127.0.0.1 22 >/dev/null 2>&1 || die "远程登录没有打开。打开后再运行一次这条命令。"
      fi
    fi
  else
    if ! command -v sshd >/dev/null 2>&1 && [ ! -x /usr/sbin/sshd ]; then
      say "安装 SSH 服务（需要 sudo 密码）……"
      if command -v apt-get >/dev/null 2>&1; then sudo apt-get update -qq && sudo apt-get install -y -qq openssh-server
      elif command -v dnf >/dev/null 2>&1; then sudo dnf install -y openssh-server
      elif command -v pacman >/dev/null 2>&1; then sudo pacman -S --noconfirm openssh
      else die "不知道怎么在这个发行版上装 openssh-server，请手动装好再运行。"; fi
    fi
    sudo systemctl enable --now ssh 2>/dev/null || sudo systemctl enable --now sshd 2>/dev/null || true
    if command -v ufw >/dev/null 2>&1 && sudo ufw status 2>/dev/null | grep -q 'Status: active'; then
      sudo ufw allow from 100.64.0.0/10 to any port 22 proto tcp >/dev/null && say "防火墙：只允许 Tailscale 地址连 22 端口"
    fi
  fi
  # 平台的公钥：只能从 Tailscale 地址（和本机）使用；旧的 aiops-centre 公钥先去掉
  mkdir -p "${HOME}/.ssh" && chmod 700 "${HOME}/.ssh"
  AK="${HOME}/.ssh/authorized_keys"
  touch "${AK}" && chmod 600 "${AK}"
  grep -v 'aiops-centre' "${AK}" > "${AK}.aiops-tmp" || true
  echo "from=\"100.64.0.0/10,fd7a:115c:a1e0::/48,127.0.0.1,::1\" ${PUBKEY}" >> "${AK}.aiops-tmp"
  mv "${AK}.aiops-tmp" "${AK}" && chmod 600 "${AK}"
  ok "已装上平台的公钥（只能从 Tailscale 网络用）：${AK}"
  for f in /etc/ssh/ssh_host_ed25519_key.pub /etc/ssh/ssh_host_ecdsa_key.pub; do
    if [ -r "${f}" ]; then HOST_KEY=$(cut -d' ' -f1,2 "${f}"); break; fi
  done
  [ -n "${HOST_KEY}" ] || HOST_KEY=$(ssh-keyscan -t ed25519 127.0.0.1 2>/dev/null | awk '{print $2" "$3}' | head -1)
  [ -n "${HOST_KEY}" ] || die "读不到这台机器的 SSH 身份（host key），SSH 服务可能没有启动。"
fi

# ---------- 2b. 接法 agent：先下载小代理（接入码报到后就失效） ----------
if [ "${CONNECTION}" = agent ]; then
  mkdir -p "${DIR}" && chmod 700 "${DIR}"
  curl -fsSL --noproxy "*" --max-time 30 "${URL}/api/v1/machine-setup/agent.py?code=${CODE}" -o "${DIR}/agent.py.new" \
    || die "下载小代理失败。"
  mv "${DIR}/agent.py.new" "${DIR}/agent.py"
fi

# ---------- 3. 报到 ----------
REPORT=$(CODE="${CODE}" NAME="${NAME}" USERNAME_="$(id -un)" TS_IP="${TS_IP}" TS_DNS="${TS_DNS}" HOST_KEY="${HOST_KEY}" \
  GPU="${GPU}" CPU="${CPU}" MEM="${MEM}" OSV="${OSV}" USER_SHELL="${USER_SHELL}" python3 -c '
import json, os, socket
e = os.environ
print(json.dumps({"code": e["CODE"], "hostname": socket.gethostname().split(".")[0], "username": e["USERNAME_"],
                  "tailscale_ip": e["TS_IP"], "tailscale_dns": e["TS_DNS"], "host_key": e["HOST_KEY"], "port": 22,
                  "gpu": e["GPU"], "cpu": e["CPU"], "memory": e["MEM"], "os_version": e["OSV"],
                  "shell": e["USER_SHELL"]}))')
ANSWER=$(curl -fsS --noproxy "*" --max-time 30 -X POST -H 'Content-Type: application/json' --data "${REPORT}" \
  "${URL}/api/v1/machine-setup/enroll") || die "报到失败：接入码可能已过期（1 小时），在「算力」页重新生成一条命令。"
MACHINE=$(printf '%s' "${ANSWER}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')

if [ "${CONNECTION}" = ssh ]; then
  ok "完成：这台机器已作为「${MACHINE}」接入平台（SSH）。回到平台「算力」页点「测试连接」，再点「打开终端」。"
  exit 0
fi

# ---------- 4. 小代理：保存令牌，设成登录后自动运行 ----------
umask 077
printf '%s' "${ANSWER}" | URL="${URL}" python3 -c '
import json, os, sys
a = json.load(sys.stdin)
cfg = {"url": os.environ["URL"], "token": a["token"], "machine_id": a["machine_id"], "name": a["name"]}
path = os.path.expanduser("~/.aiops-machine-agent/config.json")
with open(path, "w") as f:
    json.dump(cfg, f)
os.chmod(path, 0o600)'
PY=$(command -v python3)
cat > "${DIR}/status.sh" <<STATUS
#!/usr/bin/env bash
# 小代理的状态：是否在运行、能不能连上平台、最近的日志
"${PY}" "${DIR}/agent.py" --check
echo "--- 最近的日志（${DIR}/agent.log）---"
tail -n 20 "${DIR}/agent.log" 2>/dev/null
STATUS
chmod +x "${DIR}/status.sh"

if [ "${KIND}" = macos ]; then
  PLIST="${HOME}/Library/LaunchAgents/com.aiops.machine-agent.plist"
  mkdir -p "${HOME}/Library/LaunchAgents"
  cat > "${PLIST}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.aiops.machine-agent</string>
  <key>ProgramArguments</key><array><string>${PY}</string><string>${DIR}/agent.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>${DIR}/agent.log</string>
  <key>StandardErrorPath</key><string>${DIR}/agent.log</string>
</dict>
</plist>
PLIST
  launchctl bootout "gui/$(id -u)/com.aiops.machine-agent" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "${PLIST}" 2>/dev/null || launchctl load -w "${PLIST}"
  say "小代理已设为登录后自动运行（launchd：com.aiops.machine-agent）"
else
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p "${HOME}/.config/systemd/user"
    cat > "${HOME}/.config/systemd/user/aiops-machine-agent.service" <<UNIT
[Unit]
Description=AI Ops Centre machine agent
After=network-online.target

[Service]
ExecStart=${PY} ${DIR}/agent.py
Restart=always
RestartSec=10
StandardOutput=append:${DIR}/agent.log
StandardError=append:${DIR}/agent.log

[Install]
WantedBy=default.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable --now aiops-machine-agent.service
    sudo loginctl enable-linger "$(id -un)" 2>/dev/null || say "（没开 linger：要你登录后小代理才会运行）"
    say "小代理已设为开机自动运行（systemd 用户服务 aiops-machine-agent）"
  else
    nohup "${PY}" "${DIR}/agent.py" >> "${DIR}/agent.log" 2>&1 &
    say "这台机器没有 systemd 用户服务：小代理现在在后台运行，重启后要再运行：${PY} ${DIR}/agent.py"
  fi
fi

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if grep -q '已连上平台' "${DIR}/agent.log" 2>/dev/null; then break; fi
  sleep 1
done
if grep -q '已连上平台' "${DIR}/agent.log" 2>/dev/null; then
  ok "完成：这台机器已作为「${MACHINE}」接入平台（小代理）。回到平台「算力」页，它会显示在线，点「打开终端」。"
else
  say "小代理装好了，但还没连上平台。看状态：${DIR}/status.sh"
fi
if [ "${KIND}" = macos ]; then
  say "提示：Mac 睡眠时平台连不上它。要一直可用，在「系统设置 → 电池 / 能源」里设为接电源时不自动睡眠。"
fi
