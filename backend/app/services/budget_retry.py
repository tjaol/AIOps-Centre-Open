"""ADR-196 「加预算重试」: on the card of a task stopped by its incubated project's token budget, raise that budget and
go on in one click, instead of going to the 孵化 page and waiting for the next minute's resume.

`offer` is what the card shows (used, budget, a suggested new budget, whether the incubator's total cap would still
hold the task); `raise_and_retry` does it. Only a person may raise a budget: agents and the platform's own loop
cannot spend more on their own (the same rule as graduation and revive).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import Project, Task
from app.services import incubator, portfolio, runtime_settings
from app.services.errors import Conflict, Invalid, NotFound

PREFIX = "usage_limit: incubated project"
STEP = 100_000          # suggested budgets are rounded up to this
MAX_BUDGET = 1_000_000_000


def blocked_by_project_budget(task: Task) -> bool:
    return task.state in ("blocked", "failed") and (task.state_reason or "").startswith(PREFIX)


def suggest(used: int, budget: int) -> int:
    """Half the old budget again on top of what is used, at least 1.5x the old budget, rounded up to 100k."""
    base = max(budget, STEP)
    want = max(used + base // 2, base * 3 // 2)
    return min(MAX_BUDGET, -(-want // STEP) * STEP)


def offer(s: Session, task: Task) -> dict[str, Any] | None:
    project = s.get(Project, task.project_id)
    data = incubator.record(project) if project is not None else None
    if project is None or not data or not blocked_by_project_budget(task):
        return None
    used = incubator.tokens_used(s, project, data)
    budget = incubator.token_budget(s, data)
    q = portfolio.quota(s)
    return {"project_id": project.id, "project_name": project.name, "used": used, "budget": budget,
            "suggested": suggest(used, budget), "total_over": q["over"], "total_used_24h": q["used_24h"],
            "total_cap": q["cap"], "total_share": q["share"]}


def raise_and_retry(s: Session, task_id: int, new_budget: Any, *, actor: str) -> dict[str, Any]:
    from app.services.tasks import get_task, retry_task

    if not incubator._person(actor):
        raise Conflict("只有你本人能提高孵化预算 (only a person can raise a budget)", code="person_only")
    task = get_task(s, task_id, lock=True)
    if not blocked_by_project_budget(task):
        raise Conflict("这个任务不是因为孵化项目的预算停下的 (not stopped by its project's budget)",
                       code="not_budget_block")
    project = s.get(Project, task.project_id)
    data = incubator.record(project) if project is not None else None
    if project is None or not data:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    try:
        value = runtime_settings.token_budget(new_budget)
    except ValueError as exc:
        raise Invalid(f"token_budget: {exc}", code="invalid_budget") from exc
    used = incubator.tokens_used(s, project, data)
    if value <= used:
        raise Invalid(f"新预算要高于已用的 {used:,}，否则任务马上又会停下 (budget must be above {used:,})",
                      code="budget_too_low")
    old = incubator.token_budget(s, data)
    incubator.update(s, project.id, token_budget_value=value, actor=actor)
    # A person retrying starts a fresh automatic-retry allowance, as the plain 重试 does (ADR-072).
    task.metadata_json = {k: v for k, v in (task.metadata_json or {}).items() if k != "auto_retries"}
    retry_task(s, task.id)
    held = portfolio.over_total(s, project.id)
    return {"task_id": task.id, "project_id": project.id, "old_budget": old, "budget": value, "used": used,
            "held_by_total": bool(held)}
