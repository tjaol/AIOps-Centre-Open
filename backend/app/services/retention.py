"""Log retention (ADR-025).

Agents stream a lot of chatter: messages, tool calls, file-change notices, test output. Once a task
is finished and nobody has touched it for `log_retention_days`, that chatter is deleted. What makes
up the audit trail is kept for good: the task, its runs, state changes, approvals and every human or
policy decision, reviews and findings, commits, diffs, usage records and the audit log.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.models import AgentRun, RunArtifact, Task, TaskEvent
from app.services import runtime_settings
from app.services.audit import audit

FINISHED_STATES = ("completed", "failed", "cancelled")
# Streamed by the adapters (see app/workflows/agent_run.py, _drive). Everything not listed here is kept.
VERBOSE_EVENTS = ("run.message", "run.tool_call", "run.tool_result", "run.tool_decision",
                  "run.file_changed", "run.usage", "run.thinking")
VERBOSE_ARTIFACTS = ("test_report", "log")
# How often a worker runs the clean-up on its own.
INTERVAL = timedelta(hours=6)


def _old_finished_tasks(days: int, now: datetime) -> Any:
    cutoff = now - timedelta(days=days)
    return select(Task.id).where(Task.state.in_(FINISHED_STATES), Task.updated_at < cutoff)


def _delete(session: Session, stmt: Any) -> int:
    result: CursorResult[Any] = session.execute(stmt.execution_options(synchronize_session=False))  # type: ignore[assignment]
    return result.rowcount or 0


def purge_if_due(session: Session, now: datetime | None = None) -> dict[str, Any] | None:
    """Called by every worker; the advisory lock makes sure only one of them cleans at a time."""
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(7, 1)")):
        return None
    return purge(session, now=now)


def purge(session: Session, *, days: int | None = None, dry_run: bool = False,
          now: datetime | None = None, actor: str = "system") -> dict[str, Any]:
    days = runtime_settings.get(session, "log_retention_days") if days is None else days
    if not days:
        return {"days": 0, "dry_run": dry_run, "tasks": 0, "events": 0, "artifacts": 0, "skipped": "keep forever"}
    now = now or datetime.now(UTC)
    tasks = _old_finished_tasks(days, now)
    ev_where = (TaskEvent.task_id.in_(tasks), TaskEvent.event_type.in_(VERBOSE_EVENTS))
    runs = select(AgentRun.id).where(AgentRun.task_id.in_(tasks))
    art_where = (RunArtifact.run_id.in_(runs), RunArtifact.kind.in_(VERBOSE_ARTIFACTS))
    n_tasks = session.scalar(select(func.count()).select_from(tasks.subquery())) or 0
    if dry_run:
        events = session.scalar(select(func.count()).select_from(TaskEvent).where(*ev_where)) or 0
        artifacts = session.scalar(select(func.count()).select_from(RunArtifact).where(*art_where)) or 0
    else:
        events = _delete(session, delete(TaskEvent).where(*ev_where))
        artifacts = _delete(session, delete(RunArtifact).where(*art_where))
    result = {"days": days, "dry_run": dry_run, "tasks": n_tasks, "events": events, "artifacts": artifacts}
    if not dry_run and (events or artifacts):
        audit(session, action="retention.purge", target_type="system", target_id="logs",
              actor_type="system" if actor == "system" else "user", actor_id=actor, after=result)
    return result
