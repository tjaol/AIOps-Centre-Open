"""Tasks that wait for usage to come back, then carry on by themselves (ADR-077).

Two cases, both ending in state "blocked" with a reason that says why:
- `usage_limit: ...` — the platform's own rolling 24-hour cap for a provider or an account (ADR-021,
  ADR-063). As older usage drops out of the window the cap frees up; the task is retried then.
  A task over its own budget (`usage_limit: task #...`, ADR-050) never frees up and is left alone.
- `provider_limit: ...` — the agent itself reported that the subscription or API hit its limit
  (Claude's 5-hour window, a ChatGPT plan limit, HTTP 429). Retried after a wait that doubles each
  time (30, 60, 120 … minutes, capped), up to a number of tries.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentInstance, Task, TaskEvent
from app.services import limits
from app.services.errors import DomainError
from app.services.events import append_event

log = logging.getLogger("aiops.waiting")

_LIMIT_TEXT = re.compile(
    r"usage limit|rate[ _-]?limit|too many requests|\b429\b|quota|hit your (usage )?limit|limit reached|"
    r"overloaded|credit balance", re.I)
MAX_WAIT = timedelta(hours=4)


def is_provider_limit(error: str | None) -> bool:
    """The run failed because the provider refused more work for now, not because of the task."""
    return bool(error) and bool(_LIMIT_TEXT.search(error or ""))


_OLD_REFUSAL = re.compile(r"^agent_error: (Claude Code run ended with \w+|codex turn failed): ")


def was_model_refused(error: str | None) -> bool:
    """ADR-263: the run failed because its account may not use the model it asked for. Runs from before that
    decision say "agent_error: Claude Code run ended with ...: <the provider's words>"."""
    from app.adapters.base import is_model_refusal

    text = error or ""
    return text.startswith("model_refused: ") or bool(_OLD_REFUSAL.match(text)) and is_model_refusal(text)


def is_budget_block(reason: str | None) -> bool:
    """Blocked by a budget a person sets (the task's own, or its incubated project's), not by a usage window:
    it does not free up by itself (ADR-050, ADR-180)."""
    r = reason or ""
    return r.startswith(("usage_limit: task #", "usage_limit: incubated project"))


def first_wait() -> timedelta:
    return timedelta(minutes=max(1, get_settings().provider_limit_wait_minutes))


def plan_wait(task: Task, now: datetime) -> dict[str, Any] | None:
    """The next wait for a task the provider refused, or None once the tries are used up."""
    tries = int((task.metadata_json.get("limit_wait") or {}).get("tries", 0)) + 1
    if tries > get_settings().provider_limit_max_tries:
        return None
    wait = min(first_wait() * (2 ** (tries - 1)), MAX_WAIT)
    return {"tries": tries, "until": (now + wait).isoformat(), "minutes": int(wait.total_seconds() // 60)}


FAILOVER_ROLES = {"developer": "develop", "reviewer": "review", "planner": "plan"}


def failover_mode(db: Session) -> str:
    from app.services import runtime_settings

    return str(runtime_settings.get(db, "limit_failover"))


def capped(db: Session, agent: AgentInstance) -> str:
    """The platform's own 24-hour cap for this agent's provider or account, or "" (ADR-021, ADR-063)."""
    return limits.over_limit(db, agent.provider_id) or limits.over_agent_limit(db, agent.id, agent.config_json or {})


def _usable(db: Session, cand: AgentInstance, cap: str, task: Task, taken: set[str]) -> bool:
    from app.services import quota
    from app.services.assignment import _eligible, recently_limited

    role = next((r for r, c in FAILOVER_ROLES.items() if c == cap), "reviewer")
    # ADR-220: nor one whose plan quota is (nearly) used up for this kind of work
    return (_eligible(cand, cap, task.project_id) and cand.id not in taken
            and cand.id not in recently_limited(db, [cand.id]) and not capped(db, cand)
            and not quota.low(db, cand, role, task))


def _task_developer(db: Session, task: Task) -> AgentInstance | None:
    """Whose code the reviewer reads: the latest development run's agent, else the assigned developer."""
    from app.models import AgentRun

    agent_id = db.scalar(select(AgentRun.agent_instance_id).where(AgentRun.task_id == task.id,
                                                                  AgentRun.role == "developer")
                         .order_by(AgentRun.id.desc()).limit(1)) or _active(db, task.id).get("developer")
    return db.get(AgentInstance, agent_id) if agent_id else None


def failover_plan(db: Session, task: Task, role: str, limited_id: str,
                  now: datetime | None = None) -> tuple[AgentInstance, AgentInstance | None] | None:
    """ADR-078 / ADR-210: who takes over `role` from `limited_id`, which just hit a limit, so the task carries on
    now: (new agent, new reviewer or None). Another account of the same provider first (Claude A <-> Claude B),
    then, when `limit_failover` is "any", an agent of another provider (Claude <-> Codex), which runs with its own
    model and thinking effort. Skipped: agents that are off, unhealthy, outside their hours, not allowed on the
    project, already on this task, that reported their own limit in the last hours, or over their 24-hour cap.
    When the owner picked agents (limit_failover_agents), only those are used, in the owner's order.
    The cross-provider review rule still holds: a new developer from the reviewer's provider takes a new reviewer
    from another provider with it (or is not used); a new reviewer never comes from the developer's provider."""
    from app.services.assignment import active_run_count

    mode = failover_mode(db)
    cap = FAILOVER_ROLES.get(role)
    limited = db.get(AgentInstance, limited_id)
    if cap is None or limited is None or mode == "off":
        return None
    current = _active(db, task.id)
    # The current reviewer may become the developer: it then takes a new reviewer with it (below).
    taken = {a for r, a in current.items() if r != role and not (role == "developer" and r == "reviewer")}
    taken.add(limited.id)
    reviewer = db.get(AgentInstance, current["reviewer"]) if role == "developer" and current.get("reviewer") else None
    developer = _task_developer(db, task) if role == "reviewer" else None
    from app.services import runtime_settings

    # The owner's own list (limit_failover_agents) wins: only those agents, in that order, any provider.
    picked = [a for a in runtime_settings.get(db, "limit_failover_agents") if a != limited.id]
    order = {agent_id: i for i, agent_id in enumerate(picked)}
    options: list[tuple[tuple[int, bool, bool, bool, int, str], AgentInstance, AgentInstance | None]] = []
    for cand in db.scalars(select(AgentInstance).where(AgentInstance.id != limited.id).order_by(AgentInstance.id)):
        other_provider = cand.provider_id != limited.provider_id
        if picked and cand.id not in order:
            continue
        if (other_provider and mode != "any" and not picked) or not _usable(db, cand, cap, task, taken):
            continue
        if developer is not None and (cand.provider_id == developer.provider_id or cand.id == developer.id):
            continue
        new_reviewer = None
        if reviewer is not None and reviewer.provider_id == cand.provider_id:
            new_reviewer = next((r for r in db.scalars(select(AgentInstance).where(
                AgentInstance.provider_id != cand.provider_id).order_by(AgentInstance.id))
                if _usable(db, r, "review", task, taken | {cand.id})), None)
            if new_reviewer is None:
                continue
        full = active_run_count(db, cand.id) >= max(cand.max_concurrency, 1)
        from app.services import quota

        options.append(((order.get(cand.id, 0), other_provider, new_reviewer is not None, full,
                         -quota.bucket(db, cand), cand.id), cand, new_reviewer))
    if not options:
        return None
    _, agent, new_reviewer = min(options, key=lambda o: o[0])
    return agent, new_reviewer


def failover_agent(db: Session, task: Task, role: str, limited_id: str, now: datetime) -> AgentInstance | None:
    plan = failover_plan(db, task, role, limited_id, now)
    return plan[0] if plan else None


def limited_until(db: Session, now: datetime | None = None) -> dict[str, str]:
    """For each agent that reported a plan / API limit in the last 5 hours: when its latest wait ends (ADR-079)."""
    now = now or datetime.now(UTC)
    out: dict[str, str] = {}
    for ev in db.scalars(select(TaskEvent).where(TaskEvent.event_type == "task.provider_limit",
                                                 TaskEvent.created_at >= now - timedelta(hours=5))
                         .order_by(TaskEvent.id)):
        agent, until = (ev.payload or {}).get("agent_id"), (ev.payload or {}).get("until")
        if agent:
            out[str(agent)] = str(until or (ev.created_at + first_wait()).isoformat())
    return out


def _active(db: Session, task_id: int) -> dict[str, str]:
    from app.services.assignment import current_agents

    return {r: a for r, a in current_agents(db, task_id).items() if a}


def _blocked_agent(db: Session, task: Task) -> AgentInstance | None:
    ev = db.scalar(select(TaskEvent).where(TaskEvent.task_id == task.id, TaskEvent.event_type == "task.usage_limit")
                   .order_by(TaskEvent.id.desc()).limit(1))
    agent_id = (ev.payload or {}).get("agent_id") if ev is not None else None
    return db.get(AgentInstance, agent_id) if agent_id else None


def _cap_cleared(db: Session, task: Task) -> bool:
    if task.state_reason.startswith("usage_limit: task #"):
        return False   # the task's own budget: a person has to raise it
    if task.state_reason.startswith("usage_limit: incubator total"):
        # ADR-190: the incubator's share of the platform quota; frees up as usage leaves the 24-hour window.
        from app.services import portfolio

        return not portfolio.over_total(db, task.project_id)
    if is_budget_block(task.state_reason):
        # ADR-180: the incubated project's token budget (incubator.over_budget). It frees up only when a person
        # raises it, so resume then and not before: task #37 was retried every minute 3,454 times and blocked
        # again each time, while the overview said it was "waiting for usage to come back".
        from app.services import incubator

        return not incubator.over_budget(db, task.project_id)
    agent = _blocked_agent(db, task)
    if agent is None:
        return False
    return not (limits.over_limit(db, agent.provider_id)
                or limits.over_agent_limit(db, agent.id, agent.config_json or {}))


def _due(task: Task, now: datetime) -> bool:
    until = (task.metadata_json.get("limit_wait") or {}).get("until")
    try:
        return bool(until) and datetime.fromisoformat(str(until)) <= now
    except ValueError:
        return True


NO_AGENT = ("no developer available", "independent reviewer unavailable")
NO_AGENT_RETRY = timedelta(minutes=5)


def _retry_quietly(db: Session, task: Task, now: datetime, resumed: list[int]) -> None:
    """Start it again if an agent is free now; if not, just remember the try (no event every few minutes)."""
    from app.services.tasks import retry_task

    try:
        with db.begin_nested():
            retry_task(db, task.id)
            append_event(db, task, "task.auto_resumed", {"reason": task.state_reason[:300] or "agent available"})
        if task.state != "blocked":
            resumed.append(task.id)
            return
    except DomainError:
        pass
    task.metadata_json = {**task.metadata_json, "auto_resume_failed_at": now.isoformat()}


def _recently_failed(task: Task, now: datetime, wait: timedelta | None = None) -> bool:
    at = task.metadata_json.get("auto_resume_failed_at")
    try:
        return bool(at) and datetime.fromisoformat(str(at)) > now - (wait or first_wait())
    except ValueError:
        return False


def resume_waiting(db: Session, now: datetime | None = None) -> list[int]:
    """Called by the workers about once a minute; one of them at a time does the work."""
    from app.services.tasks import retry_task

    now = now or datetime.now(UTC)
    from app.services.tasks import on_hold

    if on_hold(db) or not db.scalar(text("SELECT pg_try_advisory_xact_lock(7, 3)")):
        return []
    resumed: list[int] = []
    for task in db.scalars(select(Task).where(Task.state == "blocked").order_by(Task.priority, Task.id).limit(200)):
        why = task.state_reason
        if why.startswith("provider_limit"):
            ready = _due(task, now)
        elif why.startswith("usage_limit"):
            ready = _cap_cleared(db, task)
        elif why in NO_AGENT:
            # ADR-107: blocked at start because no agent was free / enabled; try again every few minutes.
            if not _recently_failed(task, now, NO_AGENT_RETRY):
                _retry_quietly(db, task, now, resumed)
            continue
        else:
            continue
        if not ready or _recently_failed(task, now):
            continue
        try:
            with db.begin_nested():
                retry_task(db, task.id)
                append_event(db, task, "task.auto_resumed", {"reason": why[:300]})
            resumed.append(task.id)
        except DomainError as e:
            # Remember the failure so the next minutes do not repeat it (and its event) until the wait passes.
            task.metadata_json = {**task.metadata_json, "auto_resume_failed_at": now.isoformat()}
            append_event(db, task, "task.auto_resume_failed", {"error": str(e)})
            log.warning("task %s could not resume: %s", task.id, e)
    return resumed
