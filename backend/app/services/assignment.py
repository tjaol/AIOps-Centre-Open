"""Dynamic developer/reviewer selection (spec §4.2, §4.3).

No provider is ever hard-wired to a role. Any enabled instance with the needed
capability can develop or review; the only rule is that the reviewer must come
from a different provider than the developer (invariant 4.2(1) and 4.2(9)).
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import AgentAssignment, AgentInstance, AgentRun, Task, TaskEvent
from app.services.errors import Conflict, DomainError
from app.services.events import append_event

ROLE_CAPABILITY = {"developer": "develop", "reviewer": "review", "tester": "test", "planner": "plan", "fixer": "fix",
                   "challenger": "review"}


def active_assignment(session: Session, task_id: int, role: str) -> AgentAssignment | None:
    return session.scalar(
        select(AgentAssignment).where(
            AgentAssignment.task_id == task_id, AgentAssignment.role == role, AgentAssignment.active
        )
    )


def current_agents(session: Session, task_id: int) -> dict[str, str | None]:
    rows = session.execute(
        select(AgentAssignment.role, AgentAssignment.agent_instance_id).where(
            AgentAssignment.task_id == task_id, AgentAssignment.active
        )
    ).all()
    data: dict[str, str | None] = {"developer": None, "reviewer": None, "challenger": None}
    for role, agent_id in rows:
        data[role] = agent_id
    return data


_HOURS = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")


def parse_work_hours(value: Any) -> tuple[int, int] | None:
    """"22:00-08:00" -> minutes of the day (start, end); None when empty or not a range (ADR-108)."""
    m = _HOURS.match(str(value or ""))
    if not m:
        return None
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    return None if a == b else (a, b)


def in_work_hours(agent: AgentInstance, now: datetime | None = None) -> bool:
    """An agent with `work_hours` in its config takes new work only inside that window (in the platform's
    time zone, the one on the Settings page). Overnight windows such as 22:00-08:00 wrap past midnight."""
    hours = parse_work_hours((agent.config_json or {}).get("work_hours"))
    if hours is None:
        return True
    from zoneinfo import ZoneInfo

    from sqlalchemy.orm import object_session

    from app.services import runtime_settings

    session = object_session(agent)
    tz = str(runtime_settings.get(session, "digest_timezone")) if session is not None else "UTC"
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo(tz))
    minute = local.hour * 60 + local.minute
    start, end = hours
    return start <= minute < end if start < end else (minute >= start or minute < end)


def _eligible(agent: AgentInstance, capability: str, project_id: int) -> bool:
    if not agent.enabled or capability not in (agent.capabilities or []):
        return False
    if not in_work_hours(agent):
        return False
    if agent.health == "unhealthy":
        return False
    if agent.allowed_projects is not None and project_id not in agent.allowed_projects:
        return False
    return True


def active_run_count(session: Session, agent_id: str) -> int:
    return session.scalar(
        select(func.count()).select_from(AgentRun).where(
            AgentRun.agent_instance_id == agent_id, AgentRun.status == "running"
        )
    ) or 0


def capacity_block(session: Session, agent: AgentInstance, project_id: int) -> str | None:
    """Why a new run cannot start right now, or None (spec §7.2, ADR-028).

    Takes a transaction-level advisory lock so two workers cannot both see the last free slot;
    the caller creates its AgentRun in the same transaction.
    """
    from app.services import runtime_settings

    session.execute(text("SELECT pg_advisory_xact_lock(3, 0)"))
    if active_run_count(session, agent.id) >= agent.max_concurrency:
        return f"{agent.id} at max concurrency ({agent.max_concurrency})"
    running = select(func.count()).select_from(AgentRun).where(AgentRun.status == "running")
    project_cap = runtime_settings.get(session, "project_max_active_runs")
    if project_cap:
        n = session.scalar(running.join(Task, Task.id == AgentRun.task_id).where(Task.project_id == project_id)) or 0
        if n >= project_cap:
            return f"project {project_id} at its cap of {project_cap} running agents"
    global_cap = runtime_settings.get(session, "global_max_active_runs")
    if global_cap and (session.scalar(running) or 0) >= global_cap:
        return f"platform at its cap of {global_cap} running agents"
    return None


# Tasks whose work in a role is still ahead or under way (ADR-061): counted as load so a batch of tasks
# dispatched at once spreads over Claude A, Claude B and Codex instead of piling onto one agent.
IN_FLIGHT = ("queued", "running", "rework", "reviewing", "awaiting_tool_approval")


def backlog_count(session: Session, agent_id: str, role: str) -> int:
    return session.scalar(
        select(func.count()).select_from(AgentAssignment).join(Task, Task.id == AgentAssignment.task_id).where(
            AgentAssignment.agent_instance_id == agent_id, AgentAssignment.role == role,
            AgentAssignment.active, Task.state.in_(IN_FLIGHT),
        )
    ) or 0


def choose_agent(
    session: Session, *, task: Task, role: str, exclude_provider: str | None = None, exclude_agent: str = ""
) -> AgentInstance | None:
    """Pick the least-loaded eligible agent; ties broken by fewest past assignments in this role
    (this makes consecutive tasks alternate directions: A=Claude→Codex, B=Codex→Claude).
    Load counts running runs and tasks already queued for the agent in this role (ADR-061)."""
    capability = ROLE_CAPABILITY[role]
    candidates = [
        a
        for a in session.scalars(select(AgentInstance).order_by(AgentInstance.id))
        if _eligible(a, capability, task.project_id) and a.provider_id != exclude_provider and a.id != exclude_agent
    ]
    if not candidates:
        return None

    from app.services import quota

    limited = recently_limited(session, [a.id for a in candidates])
    fit = _results_fit(session, task, role, [a.id for a in candidates])

    def score(agent: AgentInstance) -> tuple[bool, bool, int, int, float, int, str]:
        busy = max(active_run_count(session, agent.id), backlog_count(session, agent.id, role))
        load = busy / max(agent.max_concurrency, 1)
        history = session.scalar(
            select(func.count()).select_from(AgentAssignment).where(
                AgentAssignment.agent_instance_id == agent.id, AgentAssignment.role == role
            )
        ) or 0
        # ADR-078: an account that just hit its plan limit goes last; it is still used if nothing else can.
        # ADR-140: among agents with room, the one with the better results on this kind of task goes first
        # (in steps of 10 points, so noise does not flip it); a full agent still waits behind a free one.
        quality = -round(fit.get(agent.id, (0.5, 0))[0] * 10)
        # ADR-220: an account short of quota for this kind of work goes last like a limited one; among the rest
        # the one with more of its plan quota left goes first (in steps of 25 %), before results and load.
        short = agent.id in limited or bool(quota.low(session, agent, role, task))
        return (short, load >= 1, -quota.bucket(session, agent), quality, load, history, agent.id)

    chosen = min(candidates, key=score)
    f, n = fit.get(chosen.id, (0.5, 0))
    if n and len({round(v[0] * 10) for v in fit.values()}) > 1:
        session.info.setdefault("results_pick", {})[(task.id, role)] = f"{round(f * 100)}% over {n} tasks"
    return chosen


def _results_fit(session: Session, task: Task, role: str, agent_ids: list[str]) -> dict[str, tuple[float, int]]:
    """ADR-140: how well each candidate did as developer on this kind of task; empty when turned off."""
    if role != "developer" or len(agent_ids) < 2:
        return {}
    from app.services import learning, runtime_settings

    if not runtime_settings.get(session, "dispatch_by_results"):
        return {}
    return learning.developer_fit(session, agent_ids, learning.categorize(task))


def recently_limited(session: Session, agent_ids: list[str]) -> set[str]:
    """Agents that reported a subscription / API limit in the last few hours (ADR-077, ADR-078)."""
    from datetime import UTC, datetime, timedelta

    if not agent_ids:
        return set()
    from app.services import quota

    since = datetime.now(UTC) - timedelta(hours=5)
    agent_col = TaskEvent.payload["agent_id"].astext
    rows = session.execute(select(agent_col, func.max(TaskEvent.created_at)).where(
        TaskEvent.event_type == "task.provider_limit", TaskEvent.created_at >= since,
        agent_col.in_(agent_ids)).group_by(agent_col))
    # ADR-220: a Claude account whose window has reset since (or that reads as usable again) is not held back
    # for the rest of the 5 hours.
    return {a for a, at in rows if a and not quota.limit_over(session, a, at)}


def _set(session: Session, task: Task, role: str, agent: AgentInstance, reason: str) -> AgentAssignment:
    old = active_assignment(session, task.id, role)
    if old is not None:
        if old.agent_instance_id == agent.id:
            return old
        old.active = False
        session.flush()
    assignment = AgentAssignment(task_id=task.id, role=role, agent_instance_id=agent.id, reason=reason)
    session.add(assignment)
    session.flush()
    append_event(
        session,
        task,
        "task.assigned",
        {"role": role, "agent_id": agent.id, "provider": agent.provider_id, "reason": reason},
        provider=agent.provider_id,
        actor_role=role,
    )
    return assignment


def assign_manual(
    session: Session, task: Task, *, developer_agent_id: str | None, reviewer_agent_id: str | None
) -> None:
    dev = session.get(AgentInstance, developer_agent_id) if developer_agent_id else None
    rev = session.get(AgentInstance, reviewer_agent_id) if reviewer_agent_id else None
    if developer_agent_id and dev is None:
        raise DomainError(f"unknown agent {developer_agent_id}", code="agent_unknown")
    if reviewer_agent_id and rev is None:
        raise DomainError(f"unknown agent {reviewer_agent_id}", code="agent_unknown")
    if dev is None:
        cur = active_assignment(session, task.id, "developer")
        dev = session.get(AgentInstance, cur.agent_instance_id) if cur else None
    if rev is None:
        cur = active_assignment(session, task.id, "reviewer")
        rev = session.get(AgentInstance, cur.agent_instance_id) if cur else None
    if dev is not None and rev is not None:
        validate_pair(dev, rev)
    if dev is not None and developer_agent_id:
        if "develop" not in dev.capabilities:
            raise DomainError(f"{dev.id} cannot develop", code="agent_capability")
        _set(session, task, "developer", dev, "manual")
    if rev is not None and reviewer_agent_id:
        if "review" not in rev.capabilities:
            raise DomainError(f"{rev.id} cannot review", code="agent_capability")
        _set(session, task, "reviewer", rev, "manual")


def validate_pair(dev: AgentInstance, rev: AgentInstance) -> None:
    if dev.id == rev.id:
        raise Conflict("an agent cannot review its own work", code="self_review")
    if dev.provider_id == rev.provider_id:
        raise Conflict(
            "cross review requires different providers (no same-provider self review)", code="same_provider"
        )


def ensure_assignments(session: Session, task: Task) -> tuple[AgentInstance | None, AgentInstance | None]:
    """Fill any missing role dynamically. Returns (developer, reviewer); reviewer None => cannot proceed."""
    dev_a = active_assignment(session, task.id, "developer")
    dev = session.get(AgentInstance, dev_a.agent_instance_id) if dev_a else None
    rev_a = active_assignment(session, task.id, "reviewer")
    rev = session.get(AgentInstance, rev_a.agent_instance_id) if rev_a else None

    if dev is None:
        from app.services import preferred

        exclude = rev.provider_id if rev else None
        # ADR-164: the owner's main developer first; the automatic pick only when it cannot take the task.
        main, why_main, fallback, others_turn = preferred.pick(session, task, exclude)
        if others_turn and main is not None:
            # ADR-171: under a share (e.g. 80%) this one goes to someone else, when anyone else can take it.
            dev = choose_agent(session, task=task, role="developer", exclude_provider=exclude, exclude_agent=main.id)
            if dev is not None:
                session.info.get("results_pick", {}).pop((task.id, "developer"), None)
                _set(session, task, "developer", dev, f"scheduler: other agents' share · {others_turn}")
                main = None
        if dev is None and main is not None:
            dev = main
            _set(session, task, "developer", dev, why_main)
        elif dev is None:
            dev = choose_agent(session, task=task, role="developer", exclude_provider=exclude)
            if dev is None:
                return None, rev
            pick = session.info.get("results_pick", {}).pop((task.id, "developer"), None)
            _set(session, task, "developer", dev, "scheduler: least loaded eligible developer"
                 + (f" · best results on this kind of task ({pick})" if pick else "")
                 + (f" · main developer unavailable: {fallback}" if fallback else ""))
            if fallback:
                append_event(session, task, "task.preferred_fallback",
                             {"preferred": preferred.resolve(session, task.project_id)["agent"], "why": fallback,
                              "to": dev.id})
    if rev is None:
        rev = choose_agent(session, task=task, role="reviewer", exclude_provider=dev.provider_id)
        if rev is None:
            return dev, None
        _set(session, task, "reviewer", rev, "scheduler: least loaded reviewer from a different provider")
    validate_pair(dev, rev)
    return dev, rev


def ensure_planner(session: Session, task: Task) -> AgentInstance | None:
    """Goal tasks (ADR-030) need only a planner: whoever is free, any provider."""
    cur = active_assignment(session, task.id, "planner")
    if cur is not None:
        return session.get(AgentInstance, cur.agent_instance_id)
    agent = choose_agent(session, task=task, role="planner")
    if agent is not None:
        _set(session, task, "planner", agent, "scheduler: least loaded planner")
    return agent


def ensure_challenger(session: Session, task: Task, developer: AgentInstance,
                      reviewer: AgentInstance) -> AgentInstance | None:
    """The "con" side of the pro/con review (ADR-062): someone who neither wrote nor already passed the
    code. Prefer a third agent from a different provider than the developer, then any third agent (e.g.
    Claude B challenging Claude A's work after Codex passed it). Keeps an earlier choice while it is
    still eligible, so every round is checked by the same challenger."""
    current = active_assignment(session, task.id, "challenger")
    if current is not None:
        agent = session.get(AgentInstance, current.agent_instance_id)
        if (agent is not None and _eligible(agent, "review", task.project_id)
                and agent.id not in (developer.id, reviewer.id)):
            return agent
    others = [a for a in session.scalars(select(AgentInstance).order_by(AgentInstance.id))
              if _eligible(a, "review", task.project_id) and a.id not in (developer.id, reviewer.id)]
    if not others:
        return None
    other_provider = [a for a in others if a.provider_id != developer.provider_id]
    pool = other_provider or others

    from app.services import quota

    def score(agent: AgentInstance) -> tuple[bool, float, int, str]:
        busy = max(active_run_count(session, agent.id), backlog_count(session, agent.id, "challenger"))
        # ADR-220: an account almost out of quota challenges only when nobody else can
        return (bool(quota.low(session, agent, "challenger")), busy / max(agent.max_concurrency, 1),
                -quota.bucket(session, agent), agent.id)

    chosen = min(pool, key=score)
    _set(session, task, "challenger", chosen,
         "scheduler: con-side reviewer who neither wrote nor passed this code"
         + ("" if chosen.provider_id != developer.provider_id else " (same provider as the developer: no other left)"))
    return chosen


def rebalance(session: Session, task: Task, role: str, agent: AgentInstance, *, first_step: bool) -> AgentInstance:
    """ADR-081: just before a step starts, hand it to another account of the same provider when
    - the assigned agent was disabled or is unhealthy (any time; even a manual choice), or
    - it is at its own concurrency limit while the other account is free, this is the task's first step
      in this role, and the assignment was automatic (a person's explicit choice is kept).
    Same provider only, so the cross-provider review rule still holds. Returns the agent to use."""
    cap = ROLE_CAPABILITY.get(role)
    current = active_assignment(session, task.id, role)
    if cap is None or current is None:
        return agent
    broken = not agent.enabled or agent.health == "unhealthy"
    # ADR-111: an automatic choice outside its working hours (ADR-108) hands over too, when someone can.
    broken = broken or (current.reason != "manual" and not in_work_hours(agent))
    full = active_run_count(session, agent.id) >= agent.max_concurrency
    # A person's choice and the main developer (ADR-164) wait for their own agent instead of moving.
    kept = current.reason == "manual" or current.reason.startswith("preferred")
    if not broken and not (full and first_step and not kept):
        return agent
    others = {a for a in current_agents(session, task.id).values() if a}
    limited = recently_limited(session, [agent.id])
    for cand in session.scalars(select(AgentInstance).where(AgentInstance.provider_id == agent.provider_id,
                                                            AgentInstance.id != agent.id).order_by(AgentInstance.id)):
        if not _eligible(cand, cap, task.project_id) or cand.id in others:
            continue
        if cand.id in recently_limited(session, [cand.id]) and not limited:
            continue
        if active_run_count(session, cand.id) >= cand.max_concurrency:
            continue
        from app.services import quota

        if quota.low(session, cand, role, task) and not quota.low(session, agent, role, task):
            continue   # ADR-220: do not move work onto an account that is shorter of quota
        _set(session, task, role, cand, "rebalance")
        append_event(session, task, "task.rebalanced", {"role": role, "from": agent.id, "to": cand.id,
                                                       "why": "unavailable" if broken else "busy"})
        return cand
    return agent

