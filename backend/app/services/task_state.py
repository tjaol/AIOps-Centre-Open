"""Single entry point for task state transitions (spec §5.3, ADR-005)."""

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.models import Task
from app.services.errors import Conflict
from app.services.events import append_event

TRANSITIONS: dict[str, set[str]] = {
    "draft": {"ready", "cancelled"},
    "ready": {"draft", "queued", "blocked", "cancelled"},
    "queued": {"running", "paused", "blocked", "failed", "cancelled"},
    # running -> awaiting_approval only for goal tasks: the human reviews the planner's breakdown (ADR-030).
    "running": {"reviewing", "awaiting_approval", "queued", "awaiting_tool_approval", "paused", "blocked", "failed",
                "cancelled"},
    # A developer run is waiting for a human to allow/deny one tool call (spec §10.1(2)).
    "awaiting_tool_approval": {"running", "paused", "failed", "cancelled"},
    "reviewing": {"awaiting_approval", "rework", "paused", "blocked", "failed", "cancelled"},
    "rework": {"running", "paused", "blocked", "failed", "cancelled"},
    "awaiting_approval": {"completed", "rework", "blocked", "cancelled"},
    "paused": {"queued", "rework", "cancelled"},
    # blocked -> awaiting_approval: retry of a failed delivery (push / PR) with the same approval (ADR-033).
    "blocked": {"queued", "awaiting_approval", "cancelled"},
    "failed": {"queued", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}

TERMINAL = {"completed", "cancelled"}
ACTIVE = {"queued", "running", "awaiting_tool_approval", "reviewing", "rework"}


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, set())


def transition(
    session: Session,
    task: Task,
    dst: str,
    *,
    reason: str = "",
    expected_version: int | None = None,
    actor: str = "system",
) -> Task:
    """Move `task` to `dst` with an optimistic-lock check. Raises Conflict on illegal moves."""
    if expected_version is not None and expected_version != task.version:
        raise Conflict(
            f"task {task.id} version is {task.version}, expected {expected_version}", code="version_conflict"
        )
    src = task.state
    if not can_transition(src, dst):
        raise Conflict(f"illegal transition {src} -> {dst}", code="illegal_transition")
    result = session.execute(
        update(Task)
        .where(Task.id == task.id, Task.version == task.version)
        .values(state=dst, state_reason=reason, version=Task.version + 1, updated_at=func.now())
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise Conflict(f"task {task.id} was modified concurrently", code="version_conflict")
    session.refresh(task)
    # ADR-159: a failure the automatic retry takes over at once is a step, not the task's end.
    retrying = dst == "failed" and bool((task.metadata_json or {}).get("retry_pending"))
    append_event(
        session,
        task,
        "task.state_changed",
        {"from": src, "to": dst, "reason": reason, "actor": actor, "version": task.version,
         **({"auto_retry": True} if retrying else {})},
    )
    if dst in ("failed", "blocked"):
        from app.services.distill import on_task_state as record_mistake  # ADR-166: every mistake is counted

        record_mistake(session, task, dst, reason, retrying)
    if dst in ("completed", "failed", "cancelled") and not retrying:
        from app.services.learning import on_task_end  # ADR-140: retrospective and lessons

        on_task_end(session, task, dst)
    if (task.metadata_json or {}).get("conversation_id"):
        from app.services.conversations import on_task_state  # ADR-138: progress in the owner's conversation

        on_task_state(session, task, src, dst, reason)
    return task
