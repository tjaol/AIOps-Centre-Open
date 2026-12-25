"""Rolling 24-hour usage limits per provider (spec Phase 4: cost / token caps).

Real agents can run unattended for hours. When a provider has used more than its limit in the last
24 hours, new runs of that provider are not started: the task goes to `blocked` with the reason,
and can be retried from the UI once usage has dropped or the limit was raised. Mock usage
(source_accuracy=simulated) never counts, and neither do conversations, brainstorms and video
summaries (ADR-252, the owner's choice: recorded for the cost pages only). A limit of 0 means no limit.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentRun, Task, UsageRecord
from app.services import runtime_settings
from app.services.errors import Invalid

WINDOW = timedelta(hours=24)


def token_limit(provider: str, session: Session | None = None) -> int:
    key = {"claude_code": "daily_token_limit_claude_code", "codex": "daily_token_limit_codex"}.get(provider)
    if key is None:
        return 0
    return int(runtime_settings.get(session, key) if session is not None else getattr(get_settings(), key))


def usage_last_24h(session: Session, provider: str) -> dict[str, Any]:
    from app.services.usage_meter import TASK_RUNS

    since = datetime.now(UTC) - WINDOW
    tokens, cost = session.execute(
        select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                      + func.coalesce(UsageRecord.output_tokens, 0)), 0),
               func.coalesce(func.sum(UsageRecord.estimated_cost), 0))
        .where(TASK_RUNS, UsageRecord.provider == provider, UsageRecord.created_at >= since,
               UsageRecord.source_accuracy != "simulated")
    ).one()
    return {"provider": provider, "tokens_24h": int(tokens or 0), "cost_24h": float(cost or 0),
            "token_limit": token_limit(provider, session),
            "cost_limit": runtime_settings.get(session, "daily_cost_limit_usd")}


def over_limit(session: Session, provider: str) -> str:
    """Empty string when the provider may start another run, otherwise the reason."""
    u = usage_last_24h(session, provider)
    if u["token_limit"] and u["tokens_24h"] >= u["token_limit"]:
        return (f"usage_limit: {provider} used {u['tokens_24h']:,} tokens in the last 24h "
                f"(limit {u['token_limit']:,}, DAILY_TOKEN_LIMIT_{provider.upper()})")
    if u["cost_limit"] and u["cost_24h"] >= u["cost_limit"]:
        return (f"usage_limit: {provider} reported ${u['cost_24h']:.2f} in the last 24h "
                f"(limit ${u['cost_limit']:.2f}, DAILY_COST_LIMIT_USD)")
    return ""


def agent_tokens_24h(session: Session, agent_id: str) -> int:
    """Real tokens one agent (one account, e.g. Claude A / Ultra) reported in the last 24 hours."""
    since = datetime.now(UTC) - WINDOW
    tokens = session.scalar(
        select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                      + func.coalesce(UsageRecord.output_tokens, 0)), 0))
        .join(AgentRun, AgentRun.id == UsageRecord.run_id)
        .where(AgentRun.agent_instance_id == agent_id, UsageRecord.created_at >= since,
               UsageRecord.source_accuracy != "simulated")
    )
    return int(tokens or 0)


def agent_token_limit(config: dict[str, Any]) -> int:
    try:
        return max(0, int(config.get("daily_token_limit") or 0))
    except (TypeError, ValueError):
        return 0


def over_agent_limit(session: Session, agent_id: str, config: dict[str, Any]) -> str:
    """ADR-063: each account can have its own 24h token cap (config_json.daily_token_limit), on top of
    the provider-wide one, so Claude A (Ultra) and Claude B (Pro) are limited separately."""
    limit = agent_token_limit(config)
    if not limit:
        return ""
    used = agent_tokens_24h(session, agent_id)
    if used >= limit:
        return f"usage_limit: {agent_id} used {used:,} tokens in the last 24h (its own limit {limit:,})"
    return ""


def task_usage(session: Session, task_id: int) -> dict[str, Any]:
    """Real-agent usage over all runs of one task. Mock (simulated) usage is reported apart."""
    real = UsageRecord.source_accuracy != "simulated"
    tokens = func.coalesce(UsageRecord.input_tokens, 0) + func.coalesce(UsageRecord.output_tokens, 0)
    row = session.execute(
        select(func.coalesce(func.sum(tokens).filter(real), 0),
               func.coalesce(func.sum(UsageRecord.estimated_cost).filter(real), 0),
               func.coalesce(func.sum(tokens).filter(~real), 0))
        .join(AgentRun, AgentRun.id == UsageRecord.run_id).where(AgentRun.task_id == task_id)
    ).one()
    return {"tokens": int(row[0] or 0), "cost_usd": float(row[1] or 0), "simulated_tokens": int(row[2] or 0)}


def task_budget(session: Session, task: Task) -> dict[str, Any]:
    """The task's own budget (metadata_json.token_budget / cost_budget_usd) or the platform default."""
    meta = task.metadata_json or {}
    out: dict[str, Any] = {}
    for key, validate, default_key in (("token_budget", runtime_settings.token_budget, "task_token_budget"),
                                       ("cost_budget_usd", runtime_settings.cost_budget, "task_cost_budget_usd")):
        try:
            out[key] = validate(meta[key])
            out[f"{key}_source"] = "task"
        except (KeyError, ValueError):
            out[key] = runtime_settings.get(session, default_key)
            out[f"{key}_source"] = "default"
    return out


def task_usage_view(session: Session, task: Task) -> dict[str, Any]:
    return {**task_usage(session, task.id), **task_budget(session, task)}


def over_task_budget(session: Session, task: Task) -> str:
    """Empty string when the task may start another real run, otherwise the reason."""
    u = task_usage_view(session, task)
    if u["token_budget"] and u["tokens"] >= u["token_budget"]:
        return (f"usage_limit: task #{task.id} used {u['tokens']:,} tokens over its runs "
                f"(task budget {u['token_budget']:,}); raise the task's token budget, then retry")
    if u["cost_budget_usd"] and u["cost_usd"] >= u["cost_budget_usd"]:
        return (f"usage_limit: task #{task.id} reported ${u['cost_usd']:.2f} over its runs "
                f"(task budget ${u['cost_budget_usd']:.2f}); raise the task's cost budget, then retry")
    return ""


def check_task_budget_fields(meta: dict[str, Any]) -> None:
    """Refuse a task whose own budget is not a valid value (None removes it and is fine)."""
    for key, validate in (("token_budget", runtime_settings.token_budget),
                          ("cost_budget_usd", runtime_settings.cost_budget)):
        if meta.get(key) is not None:
            try:
                validate(meta[key])
            except ValueError as exc:
                raise Invalid(f"metadata_json.{key}: {exc}", code="invalid_budget") from exc
