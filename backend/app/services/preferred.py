"""ADR-164: a "main developer" agent (主力开发 Agent) and the model it uses.

The owner names one agent that should do the development work (e.g. claude-02, because its account has the
most quota left) and optionally the model it runs with. Set once for the whole platform (Agents page) and,
if wanted, differently per project (project settings). A task's own developer choice still wins.

The preferred agent beats the automatic pick (load, results-based dispatch). When it cannot take a new
task, the scheduler falls back to the usual automatic pick and says why on the task (event
`task.preferred_fallback`), so nothing waits silently on an agent that cannot work.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.models import AgentInstance, Project, Task

KEY_AGENT = "preferred_developer"
KEY_MODEL = "preferred_developer_model"
KEY_SHARE = "preferred_developer_share"
SHARE_WINDOW = 20   # the share is kept over the last this-many automatic developer picks
TASK_MODEL = "developer_model"
REASON = "preferred"   # assignment.reason prefix; rebalance() keeps it like a person's choice

_MODEL = re.compile(r"[A-Za-z0-9._:/\[\]@-]{0,100}")


def model_name(value: Any) -> str:
    """"" (the agent's own model) or a model name such as opus, sonnet, claude-opus-5-5, gpt-5-codex."""
    if not isinstance(value, str) or not _MODEL.fullmatch(value.strip()):
        raise ValueError("must be a model name such as opus or gpt-5-codex (letters, digits, . _ - : / [ ] @), "
                         "or empty for the agent's own model")
    return value.strip()


def agent_ref(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{0,64}", value.strip()):
        raise ValueError("must be an agent id such as claude-02, or empty for none")
    return value.strip()


def share(value: Any) -> int:
    """Percent of the automatic development picks that go to the main developer: 1-100 (100 = all)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError("must be a whole number between 1 and 100 (percent)")
    return value


def _share_or_full(value: Any) -> int:
    try:
        return share(value)
    except ValueError:
        return 100


def resolve(session: Session, project_id: int | None) -> dict[str, Any]:
    """{"agent", "model", "share", "source"}: the project's own choice when it names an agent, else the
    platform's. agent "" = no main developer (fully automatic dispatch)."""
    from app.services import runtime_settings

    project = session.get(Project, project_id) if project_id else None
    own = (project.settings_json or {}) if project is not None else {}
    if str(own.get(KEY_AGENT) or "").strip():
        return {"agent": str(own[KEY_AGENT]).strip(), "model": str(own.get(KEY_MODEL) or "").strip(),
                "share": _share_or_full(own.get(KEY_SHARE, 100)), "source": "project"}
    agent = str(runtime_settings.get(session, KEY_AGENT) or "")
    return {"agent": agent, "model": str(runtime_settings.get(session, KEY_MODEL) or "") if agent else "",
            "share": _share_or_full(runtime_settings.get(session, KEY_SHARE)) if agent else 100,
            "source": "platform" if agent else ""}


def recent_share(session: Session, agent_id: str, project_id: int | None) -> tuple[int, int]:
    """(picks that went to the main developer, all automatic developer picks) over the last SHARE_WINDOW,
    in this project (project setting) or on the whole platform. A person's own choice is not counted."""
    from sqlalchemy import or_, select

    from app.models import AgentAssignment

    q = (select(AgentAssignment.agent_instance_id, AgentAssignment.reason)
         .where(AgentAssignment.role == "developer",
                or_(AgentAssignment.reason.startswith(REASON), AgentAssignment.reason.startswith("scheduler")))
         .order_by(AgentAssignment.assigned_at.desc(), AgentAssignment.id.desc()).limit(SHARE_WINDOW))
    if project_id:
        q = q.join(Task, Task.id == AgentAssignment.task_id).where(Task.project_id == project_id)
    rows = session.execute(q).all()
    return sum(1 for a, r in rows if a == agent_id and r.startswith(REASON)), len(rows)


def unavailable(session: Session, agent: AgentInstance | None, project_id: int | None,
                exclude_provider: str | None = None, agent_id: str = "", task: Task | None = None) -> str:
    """Why the main developer cannot take this task now ("" = it can). Busy is not a reason: the task
    queues for it, since the point is to spend that account's quota."""
    from app.services.assignment import in_work_hours, recently_limited
    from app.services.limits import over_agent_limit

    if agent is None:
        return f"{agent_id} does not exist"
    if not agent.enabled:
        return f"{agent.id} is disabled"
    if "develop" not in (agent.capabilities or []):
        return f"{agent.id} cannot develop"
    if agent.health == "unhealthy":
        return f"{agent.id} is unhealthy: {(agent.health_detail or '')[:120]}".rstrip(": ")
    if project_id and agent.allowed_projects is not None and project_id not in agent.allowed_projects:
        return f"{agent.id} is not allowed on this project"
    if not in_work_hours(agent):
        return f"{agent.id} is outside its working hours ({(agent.config_json or {}).get('work_hours')})"
    if exclude_provider and agent.provider_id == exclude_provider:
        return f"the reviewer is from the same provider ({exclude_provider})"
    if agent.id in recently_limited(session, [agent.id]):
        return f"{agent.id} hit its plan limit in the last 5 hours"
    over = over_agent_limit(session, agent.id, agent.config_json or {})
    if over:
        return over
    from app.services import quota

    # ADR-220: its plan quota is nearly used up (or too short for this kind of task): someone else develops
    return quota.low(session, agent, "developer", task)


def pick(session: Session, task: Task, exclude_provider: str | None) -> tuple[AgentInstance | None, str, str, str]:
    """(agent, assignment reason, fallback note, share note).
    agent None + both notes "" = no main developer set; agent None + fallback note = set but cannot take
    this task (the note says why); share note set = others' turn under the share (e.g. 80%): try them
    first, and use the returned main developer only when nobody else can take it."""
    pref = resolve(session, task.project_id)
    if not pref["agent"]:
        return None, "", "", ""
    agent = session.get(AgentInstance, pref["agent"])
    why = unavailable(session, agent, task.project_id, exclude_provider, pref["agent"], task)
    if why:
        return None, "", why, ""
    assert agent is not None
    label = f"{REASON}: main developer ({pref['source']} setting"
    if pref["share"] >= 100:
        return agent, label + ")", "", ""
    mine, total = recent_share(session, agent.id, task.project_id if pref["source"] == "project" else None)
    # Keep the main developer at its share of recent picks: it takes the task while below it.
    if total == 0 or mine * 100 < pref["share"] * total:
        return agent, label + f", {pref['share']}%: {mine} of last {total})", "", ""
    # Others' turn: the caller tries them first and comes back to the main developer if nobody else can.
    return (agent, label + f", {pref['share']}%: nobody else could take it)", "",
            f"{agent.id} has {mine} of the last {total} tasks (share {pref['share']}%)")


def model_for(session: Session, task: Task, agent_id: str, role: str) -> str:
    """The model a run should use instead of the agent's own ("" = the agent's own). Developer runs only:
    the task's own `developer_model`, else the main-developer model when this run's agent is the main
    developer of the task's project."""
    return model_with_source(session, task, agent_id, role)[0]


def model_with_source(session: Session, task: Task, agent_id: str, role: str) -> tuple[str, str]:
    """(model, "task" | "main" | "") — see model_for; ADR-200 shows the source on the run."""
    if role != "developer":
        return "", ""
    try:
        own = model_name(str((task.metadata_json or {}).get(TASK_MODEL) or ""))
    except ValueError:
        own = ""   # a malformed name is ignored rather than passed to the CLI
    from app.services.agent_models import fits

    agent = session.get(AgentInstance, agent_id)
    provider = agent.provider_id if agent is not None else ""
    if own and fits(provider, own):   # ADR-210: not a Claude model for a Codex agent that took over
        return own, "task"
    pref = resolve(session, task.project_id)
    return (pref["model"], "main") if pref["agent"] == agent_id and pref["model"] else ("", "")


def status(session: Session, project_id: int | None = None) -> dict[str, Any]:
    """What the panel shows: the main developer in force, its model, and whether it can take work now."""
    pref = resolve(session, project_id)
    if not pref["agent"]:
        return {**pref, "available": None, "why": ""}
    why = unavailable(session, session.get(AgentInstance, pref["agent"]), project_id, None, pref["agent"])
    mine, total = recent_share(session, pref["agent"], project_id if pref["source"] == "project" else None)
    return {**pref, "available": not why, "why": why, "recent": {"main": mine, "total": total}}
