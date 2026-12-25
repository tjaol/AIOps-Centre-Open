"""Secret redaction applied to anything we persist from agents or commands (spec §6, §9)."""

import os
import re
from typing import Any

# Exact values of these variables are always masked, whatever their format.
SECRET_ENV_VARS = ("ADMIN_TOKEN", "POSTGRES_PASSWORD", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_B",
                   "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "NOTIFY_WEBHOOK_URL",
                   "OBSERVER_TOKEN", "GITHUB_TOKEN", "LOCAL_LLM_API_KEY")

_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd)\s*[=:]\s*)['\"]?[^\s'\"]{6,}"),
]

REDACTED = "[REDACTED]"


def redact_text(value: str, extra_secrets: list[str] | None = None) -> str:
    out = value
    env_secrets = [os.environ.get(name, "") for name in SECRET_ENV_VARS]
    for secret in [*(extra_secrets or []), *env_secrets]:
        if secret and len(secret) >= 6:
            out = out.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        if pattern.groups:
            out = pattern.sub(lambda m: (m.group(1) + " " if m.group(1).lower() == "bearer" else m.group(1))
                              + REDACTED, out)
        else:
            out = pattern.sub(REDACTED, out)
    return out


def redact(value: Any, extra_secrets: list[str] | None = None) -> Any:
    if isinstance(value, str):
        return redact_text(value, extra_secrets)
    if isinstance(value, dict):
        return {k: redact(v, extra_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, extra_secrets) for v in value]
    return value


def truncate(value: str, max_bytes: int) -> tuple[str, bool]:
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value, False
    return data[:max_bytes].decode("utf-8", errors="ignore") + "\n…[truncated]", True
