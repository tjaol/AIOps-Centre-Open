"""ADR-200: each agent's own model and thinking effort (思考强度), picked on the Settings page.

Stored in the agent's `config_json` as `model` and `effort` (keys the adapters already read), so every run
the agent does uses them: development, review, planning, answers, brainstorm. Empty = the CLI's own default
(what happened before this setting existed). Saved values apply from the agent's next run, no rebuild.

Which model a run uses, highest first:
  1. the task's own `developer_model` (developer runs only)
  2. the main developer's model (ADR-164; developer runs of the main developer only)
  3. this agent's own model (this setting)
  4. the account's default (the CLI decides)
The thinking effort is this agent's own setting, else the CLI's default for the model.

The lists below are suggestions checked on 2026-12-23 against code.claude.com/docs/en/model-config and the
Codex models page; any other model id can still be typed. Update them here (one place) when models change.
"""

from __future__ import annotations

from typing import Any

# value, label. Claude Code's short aliases always mean the newest model of that family.
CATALOG: dict[str, dict[str, Any]] = {
    "claude_code": {
        "models": [
            ("opus", "opus · 最新 Opus（现在是 Opus 5.6）"),
            ("sonnet", "sonnet · 最新 Sonnet（现在是 Sonnet 5.6）"),
            ("haiku", "haiku · 最新 Haiku（现在是 Haiku 5.5）"),
            ("fable", "fable · 最新 Fable（现在是 Fable 5.2）"),
            ("opus[1m]", "opus[1m] · Opus，100 万 token 上下文"),
            ("sonnet[1m]", "sonnet[1m] · Sonnet，100 万 token 上下文"),
            ("claude-fable-5-2", "claude-fable-5-2"),
            ("claude-opus-5-6", "claude-opus-5-6"),
            ("claude-sonnet-5-6", "claude-sonnet-5-6"),
            ("claude-opus-5-5", "claude-opus-5-5"),
            ("claude-sonnet-5-5", "claude-sonnet-5-5"),
            ("claude-haiku-5-5", "claude-haiku-5-5"),
        ],
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_model": "账号默认（多是 Opus）",
        "default_effort": "模型自己的默认（5.5 以后是 medium）",
    },
    "codex": {
        "models": [
            ("gpt-6.3-astra", "gpt-6.3-astra"),
            ("gpt-6.2-sol", "gpt-6.2-sol"),
            ("gpt-6.1-terra", "gpt-6.1-terra"),
            ("gpt-6-luna", "gpt-6-luna"),
            ("gpt-6.2-astra", "gpt-6.2-astra"),
            ("gpt-6-astra", "gpt-6-astra"),
            ("gpt-6.1-sol", "gpt-6.1-sol"),
        ],
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_model": "Codex 配置里的默认",
        "default_effort": "模型自己的默认",
    },
}

PROVIDERS = tuple(CATALOG)


_CLAUDE_NAMES = ("claude", "opus", "sonnet", "haiku", "fable")
_CODEX_NAMES = ("gpt", "codex", "o1", "o3", "o4")


def model_provider(model: str) -> str:
    """Which provider a model name belongs to ("claude_code", "codex"), or "" when it cannot tell."""
    m = (model or "").strip().lower()
    if m.startswith(_CLAUDE_NAMES):
        return "claude_code"
    if m.startswith(_CODEX_NAMES):
        return "codex"
    return ""


def fits(provider: str, model: str) -> bool:
    """ADR-210: a model chosen for the task (or the main developer) only goes to an agent that can run it, so a
    task that moved from Claude to Codex after a limit is not started with "opus"."""
    owner = model_provider(model)
    return not owner or owner == provider


def effort_value(provider: str, value: Any) -> str:
    """"" (the CLI's default) or one of the provider's effort levels."""
    if value in (None, ""):
        return ""
    if value == "auto" and provider in CATALOG:
        return "auto"   # ADR-216: the platform picks the effort for each run
    levels = CATALOG.get(provider, {}).get("efforts")
    if not levels:
        raise ValueError(f"agents of provider {provider} have no thinking effort setting")
    if not isinstance(value, str) or value.strip() not in levels:
        raise ValueError(f"effort must be one of {', '.join(levels)}, auto, or empty for the model's default")
    return value.strip()


def catalog() -> dict[str, Any]:
    return {p: {**c, "models": [{"value": v, "label": label} for v, label in c["models"]]}
            for p, c in CATALOG.items()}


def run_choice(agent_config: dict[str, Any] | None, override: str, override_source: str) -> dict[str, str]:
    """What a run uses and why: {"model", "model_source", "effort"}; "" = the CLI's default.
    `override`/`override_source` come from preferred.model_with_source ("task" or "main")."""
    config = agent_config or {}
    own = str(config.get("model") or "").strip()
    model, source = (override, override_source) if override else (own, "agent") if own else ("", "default")
    return {"model": model, "model_source": source, "effort": str(config.get("effort") or "").strip()}
