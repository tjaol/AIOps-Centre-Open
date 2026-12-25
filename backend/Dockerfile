# Same image for api and worker. The worker runs the real agents:
#   - Claude Code: bundled inside the claude-agent-sdk wheel (pinned in pyproject.toml)
#   - Codex: the official npm package, pinned below
#   - bubblewrap + socat: OS sandbox used by Claude Code for Bash (Codex ships its own bubblewrap)
ARG CODEX_VERSION=0.173.0

FROM node:22-bookworm-slim AS codex
ARG CODEX_VERSION
# The npm cache survives rebuilds (BuildKit cache mount, not part of the image): ADR-055.
RUN --mount=type=cache,target=/root/.npm \
    npm install -g "@openai/codex@${CODEX_VERSION}" && codex --version

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends git bubblewrap socat ca-certificates \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /workspaces /home/app/.codex /home/app/.claude \
    && chown app:app /workspaces /home/app/.codex /home/app/.claude

# Codex CLI (node runtime + the npm package with its native binary for this architecture).
COPY --from=codex /usr/local/bin/node /usr/local/bin/node
COPY --from=codex /usr/local/lib/node_modules/@openai /usr/local/lib/node_modules/@openai
# The base image ships Python without its compiled files, and PYTHONDONTWRITEBYTECODE keeps them from being written
# later: every python start (health check, tests, agents) compiled the standard library again, 1.3 s for one import
# (ADR-254).
RUN python -m compileall -q -x '/(test|tests|idle_test|lib2to3|site-packages)/' /usr/local/lib/python3.12
RUN ln -s /usr/local/lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex && codex --version

WORKDIR /app
# Dependencies first, in their own layer: a code change then rebuilds in seconds instead of
# downloading every package again; the pip cache survives rebuilds too (ADR-055). Exact versions with
# hashes from requirements.lock, so the Mac gets the libraries CI tested (ADR-052; `make lock` regenerates it).
COPY pyproject.toml requirements.lock ./
RUN --mount=type=cache,target=/root/.cache/pip pip install --require-hashes -r requirements.lock
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
# Byte-compile once here, so container starts skip it (PYTHONDONTWRITEBYTECODE keeps the non-root
# app user from writing .pyc files at runtime).
RUN --mount=type=cache,target=/root/.cache/pip pip install --no-deps . \
    && python -m compileall -q /app/app /app/migrations \
    && chmod +x /usr/local/bin/docker-entrypoint.sh
COPY tests ./tests
RUN chown -R app:app /app

# Non-root: agents and tests never run as root (spec §9).
USER app
ENV HOME=/home/app CODEX_HOME=/home/app/.codex
EXPOSE 8000
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["api"]
