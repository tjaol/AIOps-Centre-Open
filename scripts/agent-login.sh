#!/usr/bin/env bash
# Set up the logins the real agents use. Secrets are typed with hidden input and go straight into
# .env or the worker's codex-home volume; nothing is printed or sent anywhere else.
#
#   ./scripts/agent-login.sh claude          Claude A 窗口 (claude-01): long-lived token from `claude setup-token`
#   ./scripts/agent-login.sh claude-b        Claude B 窗口 (claude-02): the same for a second Claude account
#   ./scripts/agent-login.sh claude-api-key  Claude Code: Anthropic API key instead
#   ./scripts/agent-login.sh codex           Codex: sign in with ChatGPT (device code, in the browser)
#   ./scripts/agent-login.sh codex-api-key   Codex: OpenAI API key instead
#   ./scripts/agent-login.sh status          Ask the running platform whether the agents are usable
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || { echo "No .env yet. Run ./scripts/start.sh first." >&2; exit 1; }

set_env() {  # set_env NAME VALUE  (replace or append, keep .env private)
  local name=$1 value=$2 tmp
  tmp=$(mktemp)
  grep -v -E "^#? ?${name}=" .env > "$tmp" || true
  printf '%s=%s\n' "$name" "$value" >> "$tmp"
  mv "$tmp" .env
  chmod 600 .env
}

read_secret() {  # read_secret PROMPT -> $REPLY (not echoed)
  local value
  read -r -s -p "$1: " value; echo
  [ -n "$value" ] || { echo "Nothing entered; nothing changed." >&2; exit 1; }
  REPLY=$value
}

restart_workers() {
  echo "Restarting api and worker so they pick up the change..."
  docker compose up -d api worker >/dev/null
}

case "${1:-}" in
  claude|claude-a|claude-b)
    # A and B are two separate Claude accounts ("windows"), each with its own token (ADR-055):
    #   A -> CLAUDE_CODE_OAUTH_TOKEN (agent claude-01), B -> CLAUDE_CODE_OAUTH_TOKEN_B (agent claude-02).
    if [ "$1" = claude-b ]; then var=CLAUDE_CODE_OAUTH_TOKEN_B; agent=claude-02; win=B
    else var=CLAUDE_CODE_OAUTH_TOKEN; agent=claude-01; win=A; fi
    echo "Claude ${win} window -> ${var} (agent ${agent})."
    [ "$win" = B ] && echo "Sign in with the SECOND Claude account in the browser (log out of the first one there, or use a private window)."
    echo "Step 1: create a long-lived Claude Code token (needs a Claude Pro/Max subscription)."
    if command -v claude >/dev/null 2>&1; then
      echo "Running 'claude setup-token' on this Mac. A browser window opens; approve it,"
      echo "then copy the token it prints (starts with sk-ant-oat...)."
      claude setup-token || true
    else
      echo "Claude Code is not installed on this Mac; running it inside the worker container instead."
      echo "Open the URL it prints, approve, paste the code back, then copy the token it prints."
      docker compose run --rm -it --no-deps worker sh -c \
        'exec "$(python -c "import claude_agent_sdk,os;print(os.path.join(os.path.dirname(claude_agent_sdk.__file__),\"_bundled\",\"claude\"))")" setup-token' || true
    fi
    echo
    echo "Step 2: paste the token below (input is hidden). It is written to .env only."
    read_secret "$var"
    set_env "$var" "$REPLY"
    restart_workers
    echo "Done. In the Agent centre set ${agent} to 'Real · claude_code' (enable it if it is off) and press Check."
    ;;
  claude-api-key)
    read_secret "ANTHROPIC_API_KEY (hidden)"
    set_env ANTHROPIC_API_KEY "$REPLY"
    restart_workers
    echo "Done. In the Agent centre set claude-01 to 'Real · claude_code' and press Check."
    ;;
  codex)
    echo "Signing Codex in with your ChatGPT account. Open the URL it prints and enter the code."
    echo "The login is stored in the worker's codex-home volume (not in .env)."
    docker compose run --rm -it --no-deps worker codex login --device-auth
    docker compose run --rm --no-deps worker codex login status || true
    restart_workers
    echo "Done. In the Agent centre set codex-01 to 'Real · codex' and press Check."
    ;;
  codex-api-key)
    read_secret "OPENAI_API_KEY (hidden)"
    printf '%s' "$REPLY" | docker compose run --rm -T --no-deps worker codex login --with-api-key
    docker compose run --rm --no-deps worker codex login status || true
    restart_workers
    echo "Done. In the Agent centre set codex-01 to 'Real · codex' and press Check."
    ;;
  status)
    docker compose exec -T api python -m app.tools.agent_status
    ;;
  *)
    sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
