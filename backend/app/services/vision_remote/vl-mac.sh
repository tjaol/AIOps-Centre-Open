#!/usr/bin/env bash
# AI Ops Centre: the vision model on an Apple Silicon Mac (ADR-209). The platform copies this file to the Mac as
# ~/aiops/vl/vl.sh and runs it in a terminal of the small agent; nobody has to install anything by hand.
#
#   vl.sh status MODEL   one line: ready | stopped | installing | downloading | loading | failed: <why>
#   vl.sh start MODEL    gets Ollama if missing, pulls MODEL (an Ollama tag such as qwen3-vl:8b-instruct-q8_0),
#                        serves it on 127.0.0.1:8011 as "aiops-vl", returns at once
#   vl.sh touch          "still in use": the server stops by itself after AIOPS_VL_IDLE minutes without a job
#   vl.sh stop           stops the server now (frees the memory)
#
# Uses an Ollama that is already installed (brew, Ollama.app) when it is 0.12.7 or newer, else a private copy in ~/aiops/vl/ollama; the models go
# where Ollama keeps them anyway (~/.ollama/models), so an existing download is reused. Bash 3.2 compatible.
set -u
DIR="${AIOPS_VL_HOME:-$HOME/aiops/vl}"
PORT="${AIOPS_VL_PORT:-8011}"
IDLE_MIN="${AIOPS_VL_IDLE:-20}"
NEED_GB="${AIOPS_VL_NEED_GB:-15}"
STATE="$DIR/state"
LOG="$DIR/serve.log"
PIDF="$DIR/serve.pid"
USED="$DIR/last_used"
mkdir -p "$DIR"
export OLLAMA_HOST="127.0.0.1:${PORT}"

say() { echo "$*" > "$STATE"; echo "[$(date '+%F %T')] $*" >> "$LOG"; }

alive() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

served() {   # the server answers and serves MODEL as aiops-vl
  local out
  out=$(curl -s --noproxy '*' --max-time 5 "http://127.0.0.1:${PORT}/v1/models" 2>/dev/null) || return 1
  case "$out" in *aiops-vl*) [ -f "$DIR/model" ] && [ "$(cat "$DIR/model")" = "$1" ] ;; *) return 1 ;; esac
}

status() {
  if served "$1"; then echo "ready"; return; fi
  if alive; then cat "$STATE" 2>/dev/null || echo "loading"; return; fi
  local s; s=$(cat "$STATE" 2>/dev/null || echo stopped)
  case "$s" in
    failed*|stopped*) echo "$s" ;;
    *) echo "failed: 视觉模型服务意外退出：$(tail -n 3 "$LOG" 2>/dev/null | tr '\n' ' ' | cut -c1-300)" ;;
  esac
}

new_enough() {   # Qwen3-VL needs Ollama 0.12.7 or newer
  local v; v=$("$1" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -n 1)
  [ -n "$v" ] || return 1
  local a b c; IFS=. read -r a b c <<< "$v"
  [ "$a" -gt 0 ] || [ "$b" -gt 12 ] || { [ "$b" -eq 12 ] && [ "$c" -ge 7 ]; }
}

find_ollama() {   # our own copy first, then one already installed if it is new enough (an old one stays untouched)
  local p
  for p in "$DIR/ollama/ollama" "$(command -v ollama 2>/dev/null)" /opt/homebrew/bin/ollama /usr/local/bin/ollama \
           /Applications/Ollama.app/Contents/Resources/ollama; do
    [ -n "$p" ] && [ -x "$p" ] && new_enough "$p" && { echo "$p"; return 0; }
  done
  return 1
}

free_gb() { df -k "$HOME" | awk 'NR==2 {print int($4 / 1048576)}'; }

serve() {
  local model="$1" bin
  echo $$ > "$PIDF"
  trap 'exit 0' TERM INT HUP
  trap 'rm -f "$PIDF"' EXIT
  [ "$(uname -m)" = "arm64" ] || { say "failed: 这台 Mac 不是 Apple 芯片，跑不动视觉模型"; return; }
  if ! bin=$(find_ollama); then
    say "installing"
    mkdir -p "$DIR/ollama"
    curl -fsSL --max-time 900 https://github.com/ollama/ollama/releases/latest/download/ollama-darwin.tgz \
      -o "$DIR/ollama.tgz" >> "$LOG" 2>&1 && tar -xzf "$DIR/ollama.tgz" -C "$DIR/ollama" >> "$LOG" 2>&1
    rm -f "$DIR/ollama.tgz"
    bin=$(find_ollama) || { say "failed: 下载 Ollama 失败（连不上 github.com，可以先装 Ollama.app 或 brew install ollama）"; return; }
  fi
  echo "$bin" > "$DIR/ollama-path"
  say "loading"
  # without a context limit a new Ollama sizes it for the model's maximum (256K) and takes ~47 GB of memory
  OLLAMA_KEEP_ALIVE="${IDLE_MIN}m" OLLAMA_CONTEXT_LENGTH="${AIOPS_VL_CTX:-16384}" "$bin" serve >> "$LOG" 2>&1 &
  local opid=$!
  trap 'kill $opid 2>/dev/null; rm -f "$PIDF"' EXIT
  local waited=0
  until curl -s --noproxy '*' --max-time 3 "http://127.0.0.1:${PORT}/api/version" >/dev/null 2>&1; do
    kill -0 $opid 2>/dev/null || { say "failed: Ollama 没能启动：$(tail -n 2 "$LOG" | tr '\n' ' ' | cut -c1-300)"; return; }
    sleep 2; waited=$((waited + 2))
    [ $waited -lt 120 ] || { say "failed: Ollama 两分钟还没启动好"; return; }
  done
  if ! "$bin" show "$model" >/dev/null 2>&1; then
    local free; free=$(free_gb)
    if [ "$free" -lt "$NEED_GB" ]; then
      say "failed: 硬盘只剩 ${free} GB，下载 $model 至少要 ${NEED_GB} GB（这次没删任何东西）"; return
    fi
    say "downloading"
    # our own downloader first (IPv4, 12 ranges at a time, resumes, sha256 checked): Ollama's own pull stalls on
    # networks where its storage host times out over IPv6; then Ollama's pull as a second try
    if ! python3 "$DIR/fetch.py" "$model" >> "$LOG" 2>&1 || ! "$bin" show "$model" >/dev/null 2>&1; then
      "$bin" pull "$model" >> "$LOG" 2>&1 || { say "failed: 下载模型 $model 失败：$(tail -n 1 "$LOG" | tr '\r' '\n' | tail -n 1 | cut -c1-200)"; return; }
    fi
  fi
  "$bin" cp "$model" aiops-vl >> "$LOG" 2>&1 || { say "failed: 准备模型失败"; return; }
  echo "$model" > "$DIR/model"
  date +%s > "$USED"
  say "ready"
  while kill -0 $opid 2>/dev/null; do
    sleep 60
    local last; last=$(cat "$USED" 2>/dev/null || echo 0)
    if [ $(( $(date +%s) - last )) -gt $((IDLE_MIN * 60)) ] && ! ls "$DIR"/jobs/*/running >/dev/null 2>&1; then
      say "stopped"
      return
    fi
  done
  say "failed: Ollama 退出了：$(tail -n 2 "$LOG" | tr '\n' ' ' | cut -c1-300)"
}

case "${1:-}" in
  status) status "${2:?model}" ;;
  start)
    model="${2:?model}"
    if served "$model"; then date +%s > "$USED"; echo "ready"; exit 0; fi
    if alive; then
      if [ "$(cat "$STATE" 2>/dev/null)" = "ready" ]; then
        kill -- -"$(cat "$PIDF")" 2>/dev/null || kill "$(cat "$PIDF")" 2>/dev/null; sleep 3
      else
        cat "$STATE"; exit 0
      fi
    fi
    : > "$LOG"
    say "starting"
    nohup bash "$0" _serve "$model" < /dev/null >> "$LOG" 2>&1 &
    echo "starting" ;;
  _serve) serve "${2:?model}" ;;
  touch) date +%s > "$USED" ;;
  stop)   # returns once the server is really gone, so a start right after does not meet the old one
    if alive; then
      pid=$(cat "$PIDF")
      pkill -P "$pid" 2>/dev/null; kill "$pid" 2>/dev/null
      n=0; while kill -0 "$pid" 2>/dev/null && [ $n -lt 30 ]; do sleep 1; n=$((n + 1)); done
      kill -9 "$pid" 2>/dev/null
    fi
    rm -f "$PIDF"; say "stopped"; echo "stopped" ;;
  *) echo "usage: vl.sh status|start|touch|stop MODEL" >&2; exit 64 ;;
esac
