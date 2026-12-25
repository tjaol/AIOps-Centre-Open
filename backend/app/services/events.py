"""Append-only task event log (spec §6, §6.1)."""

from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Task, TaskEvent
from app.services import notify
from app.services.redact import redact, truncate


def _cap(payload: dict[str, Any]) -> dict[str, Any]:
    limit = get_settings().max_event_text_bytes
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if isinstance(value, str):
            value, _ = truncate(value, limit)
        out[key] = value
    return out


def append_event(
    session: Session,
    task: Task,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    run_id: int | None = None,
    provider: str | None = None,
    actor_role: str | None = None,
    idempotency_key: str | None = None,
) -> TaskEvent | None:
    """Append one event. Per-task seq is allocated under a row lock on the task.

    Returns None when `idempotency_key` was already recorded (replay).
    """
    if idempotency_key:
        existing = session.scalar(select(TaskEvent).where(TaskEvent.idempotency_key == idempotency_key))
        if existing is not None:
            return None
    # Serialize seq allocation per task.
    session.execute(text("SELECT pg_advisory_xact_lock(1, CAST(:tid AS integer))"), {"tid": task.id})
    next_seq = (
        session.scalar(select(func.coalesce(func.max(TaskEvent.seq), 0)).where(TaskEvent.task_id == task.id))
        or 0
    ) + 1
    event = TaskEvent(
        project_id=task.project_id,
        task_id=task.id,
        run_id=run_id,
        seq=next_seq,
        event_type=event_type,
        provider=provider,
        actor_role=actor_role,
        idempotency_key=idempotency_key,
        payload=_cap(redact(payload or {})),
    )
    session.add(event)
    session.flush()
    notify.collect(session, task.id, task.title, event_type, event.payload)
    return event


def event_to_dict(e: TaskEvent) -> dict[str, Any]:
    return {
        "event_id": e.id,
        "project_id": e.project_id,
        "task_id": e.task_id,
        "run_id": e.run_id,
        "seq": e.seq,
        "provider": e.provider,
        "actor_role": e.actor_role,
        "event_type": e.event_type,
        "timestamp": e.created_at.isoformat() if e.created_at else None,
        "payload": e.payload,
    }
