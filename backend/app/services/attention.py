"""What needs a person's attention right now (ADR-045): one list for the dashboard.

Each item has a stable `kind`, a `severity` (error / warning), links (task, agent, approval) and the
facts behind it. The page words them; the server does not invent advice it cannot check.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentInstance, AgentRun, Approval, Job, Task, TaskDependency, TaskEvent
from app.services import explain, limits, runtime_settings, selfrepair

OLD_APPROVAL = timedelta(hours=12)
RECENT = timedelta(days=7)
LIMIT_WARN = 0.8
MAX_PER_KIND = 20


def _stale_after() -> timedelta:
    # Workers heartbeat every few seconds; three missed leases means no worker is looking after the run.
    return timedelta(seconds=max(3 * get_settings().job_lease_seconds, 180))


def attention_items(db: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now(UTC)
    items: list[dict[str, Any]] = []

    stale = now - _stale_after()
    for run in db.scalars(select(AgentRun).where(
            AgentRun.status == "running",
            func.coalesce(AgentRun.last_heartbeat_at, AgentRun.started_at) < stale)
            .order_by(AgentRun.id).limit(MAX_PER_KIND)):
        seen = run.last_heartbeat_at or run.started_at
        items.append({"kind": "stale_run", "severity": "error", "task_id": run.task_id, "run_id": run.id,
                      "agent_id": run.agent_instance_id, "since": seen.isoformat(),
                      "minutes": int((now - seen).total_seconds() // 60)})

    # ADR-085: past their due time and not finished.
    for task in db.scalars(select(Task).where(Task.due_at.is_not(None), Task.due_at < now,
                                              Task.state.not_in(("completed", "cancelled")))
                           .order_by(Task.due_at).limit(MAX_PER_KIND)):
        assert task.due_at is not None
        items.append({"kind": "overdue", "severity": "warning", "task_id": task.id, "title": task.title,
                      "state": task.state, "since": task.due_at.isoformat(),
                      "hours": int((now - task.due_at).total_seconds() // 3600)})

    # ADR-079: blocked only to wait for usage (ADR-077); they continue by themselves, so one calm line.
    waiting_rows = db.execute(select(Task.id, Task.metadata_json).where(
        Task.state == "blocked", or_(Task.state_reason.startswith("provider_limit"),
                                     Task.state_reason.startswith("usage_limit:") &
                                     ~Task.state_reason.startswith("usage_limit: task #") &
                                     # ADR-180: a project budget does not come back by itself; it is a problem
                                     ~Task.state_reason.startswith("usage_limit: incubated project")))).all()
    if waiting_rows:
        nexts = sorted(str((m or {}).get("limit_wait", {}).get("until", "")) for _, m in waiting_rows)
        nexts = [n for n in nexts if n]
        items.append({"kind": "waiting_for_limit", "severity": "warning", "count": len(waiting_rows),
                      "next": nexts[0][11:16] + " UTC" if nexts else "—",
                      "task_ids": [i for i, _ in waiting_rows][:20]})
    skip_ids = {i for i, _ in waiting_rows}

    problems = select(Task).where(Task.state.in_(("failed", "blocked")))
    if skip_ids:
        problems = problems.where(Task.id.not_in(skip_ids))
    stopped = list(db.scalars(problems.order_by(Task.updated_at.desc()).limit(MAX_PER_KIND)))
    # ADR-259: when it stopped. updated_at also moves when someone only edits the task, and an alert that was seen
    # must not come back for that.
    ids = [t.id for t in stopped]
    rows = db.execute(select(TaskEvent.task_id, func.max(TaskEvent.created_at)).where(
        TaskEvent.task_id.in_(ids), TaskEvent.event_type == "task.state_changed")
        .group_by(TaskEvent.task_id)).all() if ids else []
    stopped_at = {i: at for i, at in rows}
    for task in stopped:
        # ADR-180: the alert says in Chinese why and what to do (the same words as the task card, ADR-179); the
        # recorded reason, often an agent's or git's English, stays in `reason` for the folded original.
        card = explain.explain(db, task) or {}
        items.append({"kind": f"task_{task.state}", "severity": "error" if task.state == "failed" else "warning",
                      "task_id": task.id, "title": task.title, "reason": task.state_reason[:300],
                      "headline": card.get("headline", ""), "fix": card.get("fix", ""),
                      "stopped_at": stopped_at.get(task.id, task.updated_at).isoformat(),
                      "since": task.updated_at.isoformat()})

    # Auto-start tasks (ADR-071) that will never start by themselves: something they wait on ended badly.
    dep = Task.__table__.alias("dep")
    stuck = db.execute(
        select(Task, dep.c.id, dep.c.state)
        .join(TaskDependency, TaskDependency.task_id == Task.id)
        .join(dep, dep.c.id == TaskDependency.depends_on_task_id)
        .where(Task.state == "ready", Task.metadata_json["auto_start"].as_boolean().is_(True),
               dep.c.state.in_(("failed", "cancelled", "blocked")))
        .order_by(Task.id).limit(MAX_PER_KIND)).all()
    # ADR-180: a task held up by one that is already on the list is a line under that one ("#29、#33 在等它"),
    # not an alert of its own; one problem, one line.
    by_task = {i["task_id"]: i for i in items if i["kind"] in ("task_failed", "task_blocked")}
    for task, dep_id, dep_state in stuck:
        if dep_id in by_task:
            by_task[dep_id].setdefault("waiting_ids", []).append(task.id)
            continue
        items.append({"kind": "chain_stuck", "severity": "warning", "task_id": task.id, "title": task.title,
                      "blocked_by": dep_id, "blocked_state": dep_state})
    for item in by_task.values():
        if item.get("waiting_ids"):
            item["waiting"] = "、".join(f"#{i}" for i in item["waiting_ids"])

    # ADR-094: an automatic or scheduled start that failed leaves the task ready and quiet; say so until someone acts.
    latest = select(func.max(TaskEvent.id)).where(TaskEvent.task_id == Task.id).correlate(Task).scalar_subquery()
    for task, ev in db.execute(
            select(Task, TaskEvent).join(TaskEvent, TaskEvent.id == latest)
            .where(Task.state == "ready", TaskEvent.event_type == "task.auto_start_failed")
            .order_by(Task.id).limit(MAX_PER_KIND)).all():
        items.append({"kind": "auto_start_failed", "severity": "warning", "task_id": task.id, "title": task.title,
                      "reason": str((ev.payload or {}).get("error") or "")[:300]})

    for appr in db.scalars(select(Approval).where(Approval.status == "pending",
                                                  Approval.created_at < now - OLD_APPROVAL)
                           .order_by(Approval.created_at).limit(MAX_PER_KIND)):
        items.append({"kind": "old_approval", "severity": "warning", "task_id": appr.task_id,
                      "approval_id": appr.id, "category": appr.category, "since": appr.created_at.isoformat(),
                      "hours": int((now - appr.created_at).total_seconds() // 3600)})

    # ADR-137: a failed job stops being news once its task moved on: the task ended, or a later job of the
    # same task was queued, ran or finished (a retry, by a person or by the platform, took over).
    later = Job.__table__.alias("later")
    moved_on = select(later.c.id).where(later.c.task_id == Job.task_id, later.c.id > Job.id,
                                        later.c.status.in_(("queued", "running", "done"))).exists()
    task_ended = select(Task.id).where(Task.id == Job.task_id,
                                       Task.state.in_(("completed", "cancelled"))).exists()
    for job in db.scalars(select(Job).where(Job.status == "failed", Job.updated_at >= now - RECENT,
                                            ~moved_on, ~task_ended)
                          .order_by(Job.updated_at.desc()).limit(MAX_PER_KIND)):
        items.append({"kind": "job_failed", "severity": "error", "task_id": job.task_id, "job_id": job.id,
                      "job_kind": job.kind, "attempts": job.attempts, "reason": job.last_error[:300],
                      "since": job.updated_at.isoformat()})

    for agent in db.scalars(select(AgentInstance).where(
            AgentInstance.enabled.is_(True),
            or_(AgentInstance.health == "unhealthy", AgentInstance.health == "degraded"))
            .order_by(AgentInstance.id)):
        items.append({"kind": "agent_unhealthy", "severity": "error" if agent.health == "unhealthy" else "warning",
                      "agent_id": agent.id, "health": agent.health, "reason": agent.health_detail[:300]})

    degraded = db.scalar(select(func.count()).select_from(AgentRun).where(
        AgentRun.degraded_reason != "", AgentRun.started_at >= now - limits.WINDOW)) or 0
    if degraded:
        items.append({"kind": "degraded_runs", "severity": "warning", "count": int(degraded)})

    for provider in ("claude_code", "codex"):
        u = limits.usage_last_24h(db, provider)
        for used, cap, unit in ((u["tokens_24h"], u["token_limit"], "tokens"), (u["cost_24h"], u["cost_limit"], "usd")):
            if cap and used >= LIMIT_WARN * cap:
                items.append({"kind": "usage_limit", "severity": "error" if used >= cap else "warning",
                              "provider": provider, "unit": unit, "used": used, "limit": cap})

    # ADR-064: set-up gaps that silently stop the agents from working side by side.
    enabled = list(db.scalars(select(AgentInstance).where(AgentInstance.enabled.is_(True))))
    cap = int(runtime_settings.get(db, "project_max_active_runs") or 0)
    if len(enabled) >= 3 and 0 < cap < len(enabled):
        items.append({"kind": "parallel_capped", "severity": "warning", "agents": len(enabled), "cap": cap})
    for agent in db.scalars(select(AgentInstance).where(AgentInstance.enabled.is_(False))
                            .order_by(AgentInstance.id)):
        var = str((agent.config_json or {}).get("credential_env") or "")
        if var and os.environ.get(var):
            items.append({"kind": "account_ready", "severity": "warning", "agent_id": agent.id, "variable": var})

    items.extend(_ci_agent_offline(db, now))
    # ADR-253: two fixes of the platform's own code did not cure it; until then it is not the owner's business.
    items += [{"kind": "platform_error", "severity": "warning", **e} for e in selfrepair.stuck(db)]

    order = {"error": 0, "warning": 1}
    items.sort(key=lambda i: order[i["severity"]])
    return items


CI_OFFLINE_AFTER = timedelta(minutes=5)


def _ci_agent_offline(db: Session, now: datetime) -> list[dict[str, Any]]:
    """ADR-197: CI runs wait and no local CI agent asks for work (Dec 12: 9 runs queued for hours after a reboot,
    tasks #28 and #37 approved but not merged). One line that names who waits and the one thing to do."""
    from app.services import proof, waiting_on

    oldest = proof.oldest_queued(db)
    if oldest is None or now - oldest < CI_OFFLINE_AFTER:
        return []
    agent = proof.agent_status(db)
    if agent["online"]:
        return []
    tasks = waiting_on.local_ci_task_ids(db)
    away = agent["minutes_away"] if agent["last_seen"] and agent["minutes_away"] is not None else None
    return [{"kind": "ci_agent_offline" if away is not None else "ci_agent_never",
             "severity": "error" if tasks else "warning",
             "queued": proof.queued_count(db), "minutes": away, "runner": agent["runner"],
             "queued_minutes": int((now - oldest).total_seconds() // 60),
             "task_ids": tasks, "tasks": "、".join(f"#{i}" for i in tasks) or "—",
             "fix": "在安装目录双击「本机CI.cmd」：它在后台运行（不开窗口），并设成开机自启"}]
