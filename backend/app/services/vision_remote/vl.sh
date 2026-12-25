#!/usr/bin/env bash
# AI Ops Centre: the vision model on this GPU machine (ADR-209). The platform copies this file here over SSH and
# runs it; nobody has to install anything by hand.
#
#   vl.sh status MODEL   one line: ready | stopped | installing | downloading | loading | failed: <why>
#   vl.sh start MODEL    installs what is missing (first time only, in ~/aiops/vl), starts the server, returns at once
#   vl.sh touch          "still in use": the server stops by itself after AIOPS_VL_IDLE minutes without a job
#   vl.sh stop           stops the server now (frees the GPU)
#
# Everything stays in ~/aiops/vl (a Python venv with vLLM, the Hugging Face cache). The server listens on
# 127.0.0.1 only. When pypi.org cannot be reached, the Tsinghua PyPI mirror is used; when huggingface.co cannot,
# the platform's HF relay through the owner's PC (ADR-211, if it is on) and then hf-mirror.com.
set -u
DIR="${AIOPS_VL_HOME:-$HOME/aiops/vl}"
PORT="${AIOPS_VL_PORT:-8011}"
IDLE_MIN="${AIOPS_VL_IDLE:-20}"
VENV="$DIR/venv"
STATE="$DIR/state"
LOG="$DIR/serve.log"
PIDF="$DIR/serve.pid"
USED="$DIR/last_used"
mkdir -p "$DIR"
export HF_HOME="$DIR/hf"

say() { echo "$*" > "$STATE"; echo "[$(date '+%F %T')] $*" >> "$LOG"; }

alive() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

served() {   # the server answers and serves MODEL
  local out
  out=$(curl -s --max-time 5 "http://127.0.0.1:$PORT/v1/models" 2>/dev/null) || return 1
  case "$out" in *"\"$1\""*|*"aiops-vl"*) [ -f "$DIR/model" ] && [ "$(cat "$DIR/model")" = "$1" ] ;; *) return 1 ;; esac
}

status() {
  local model="$1"
  if served "$model"; then echo "ready"; return; fi
  if alive; then cat "$STATE" 2>/dev/null || echo "loading"; return; fi
  local s; s=$(cat "$STATE" 2>/dev/null || echo stopped)
  case "$s" in
    failed*|stopped*) echo "$s" ;;
    *) echo "failed: 视觉模型服务意外退出：$(tail -n 3 "$LOG" 2>/dev/null | tr '\n' ' ' | cut -c1-300)" ;;
  esac
}

reach() { curl -s -o /dev/null --max-time 8 -I "$1"; }

install() {
  [ -x "$VENV/bin/vllm" ] && return 0
  say "installing"
  local index=() py=""
  reach https://pypi.org/simple/pip/ || index=(--index-url https://pypi.tuna.tsinghua.edu.cn/simple)
  if command -v uv >/dev/null 2>&1; then py=uv
  elif [ -x "$DIR/bin/uv" ]; then py="$DIR/bin/uv"
  elif curl -sL --max-time 300 https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-unknown-linux-gnu.tar.gz \
        -o "$DIR/uv.tgz" && mkdir -p "$DIR/bin" && tar -xzf "$DIR/uv.tgz" -C "$DIR/bin" --strip-components=1; then
    py="$DIR/bin/uv"
  fi
  if [ -n "$py" ]; then
    "$py" venv --python 3.12 "$VENV" >> "$LOG" 2>&1 || "$py" venv "$VENV" >> "$LOG" 2>&1 || return 1
    VIRTUAL_ENV="$VENV" "$py" pip install ${index[@]+"${index[@]}"} "vllm>=0.11" "huggingface_hub[cli]" >> "$LOG" 2>&1 || return 1
  else
    python3 -m venv "$VENV" >> "$LOG" 2>&1 || { say "failed: 这台机器缺 python3-venv（sudo apt install python3-venv）"; return 2; }
    "$VENV/bin/pip" install -q ${index[@]+"${index[@]}"} --upgrade pip >> "$LOG" 2>&1
    "$VENV/bin/pip" install ${index[@]+"${index[@]}"} "vllm>=0.11" "huggingface_hub[cli]" >> "$LOG" 2>&1 || return 1
  fi
  [ -x "$VENV/bin/vllm" ]
}

fetch_model() {
  "$VENV/bin/python" -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1])" \
    "$1" >> "$LOG" 2>&1
}

download() {   # huggingface.co directly, else through the owner's PC (HF 中转, ADR-211), else hf-mirror.com
  say "downloading"
  local relay="http://127.0.0.1:${AIOPS_HF_RELAY_PORT:-18899}"
  if reach https://huggingface.co; then
    fetch_model "$1" && return 0
  fi
  if curl -s -o /dev/null --max-time 8 -I -x "$relay" https://huggingface.co; then
    echo "[$(date '+%F %T')] 经 HF 中转（主人电脑）下载 $1" >> "$LOG"
    HTTPS_PROXY="$relay" https_proxy="$relay" NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
      fetch_model "$1" && return 0
  fi
  HF_ENDPOINT=https://hf-mirror.com fetch_model "$1"
}

serve() {   # runs in the background (start): install, download, serve, stop when idle
  local model="$1" rc
  echo $$ > "$PIDF"
  trap 'exit 0' TERM INT HUP
  local free; free=$(df -k "$HOME" | awk 'NR==2 {print int($4 / 1048576)}')
  if [ ! -x "$VENV/bin/vllm" ] && [ "$free" -lt "${AIOPS_VL_NEED_GB:-30}" ]; then
    say "failed: 硬盘只剩 ${free} GB，装 vLLM 和模型至少要 ${AIOPS_VL_NEED_GB:-30} GB（这次没删任何东西）"; rm -f "$PIDF"; return
  fi
  install; rc=$?
  if [ $rc -ne 0 ]; then
    [ $rc -eq 2 ] || say "failed: 安装 vLLM 失败：$(tail -n 2 "$LOG" | tr '\n' ' ' | cut -c1-300)"
    rm -f "$PIDF"; return
  fi
  download "$model" || { say "failed: 下载模型 $model 失败（huggingface.co、HF 中转和 hf-mirror.com 都不行）"; rm -f "$PIDF"; return; }
  say "loading"
  echo "$model" > "$DIR/model"
  date +%s > "$USED"
  HF_HUB_OFFLINE=1 "$VENV/bin/vllm" serve "$model" --host 127.0.0.1 --port "$PORT" --served-model-name aiops-vl \
    --max-model-len 12288 --gpu-memory-utilization 0.90 --max-num-seqs 4 --enforce-eager \
    --limit-mm-per-prompt '{"image": 6, "video": 0}' >> "$LOG" 2>&1 &
  local vpid=$!
  trap 'kill $vpid 2>/dev/null; rm -f "$PIDF"' EXIT
  local waited=0
  until served "$model"; do
    if ! kill -0 $vpid 2>/dev/null; then
      say "failed: 视觉模型启动失败：$(grep -iE 'error|out of memory' "$LOG" | tail -n 2 | tr '\n' ' ' | cut -c1-300)"
      return
    fi
    sleep 5; waited=$((waited + 5))
    [ $waited -lt 1200 ] || { say "failed: 视觉模型 20 分钟还没启动好"; return; }
  done
  say "ready"
  while kill -0 $vpid 2>/dev/null; do
    sleep 60
    local last; last=$(cat "$USED" 2>/dev/null || echo 0)
    if [ $(( $(date +%s) - last )) -gt $((IDLE_MIN * 60)) ] && ! ls "$DIR"/jobs/*/running >/dev/null 2>&1; then
      say "stopped"
      return
    fi
  done
  say "failed: 视觉模型服务退出了：$(tail -n 2 "$LOG" | tr '\n' ' ' | cut -c1-300)"
}

case "${1:-}" in
  status) status "${2:?model}" ;;
  start)
    model="${2:?model}"
    if served "$model"; then date +%s > "$USED"; echo "ready"; exit 0; fi
    if alive; then
      if [ "$(cat "$DIR/model" 2>/dev/null)" != "$model" ] && [ "$(cat "$STATE")" = "ready" ]; then
        kill -- -"$(cat "$PIDF")" 2>/dev/null; sleep 3
      else
        cat "$STATE"; exit 0
      fi
    fi
    : > "$LOG"
    say "starting"
    setsid nohup bash "$0" _serve "$model" < /dev/null >> "$LOG" 2>&1 &
    echo "starting" ;;
  _serve) serve "${2:?model}" ;;
  touch) date +%s > "$USED" ;;
  stop)
    if alive; then kill -- -"$(cat "$PIDF")" 2>/dev/null; fi
    say "stopped"; echo "stopped" ;;
  *) echo "usage: vl.sh status|start|touch|stop MODEL" >&2; exit 64 ;;
esac
