"""PostgreSQL work queue: SELECT ... FOR UPDATE SKIP LOCKED + leases (ADR-003, ADR-007)."""

from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentRun, Job, Task
from app.services.events import append_event

# Workers LISTEN on this channel and wake up as soon as a job becomes runnable, instead of waiting for
# their next poll (ADR-055). Polling stays as the fallback, so a lost notification only costs one poll.
CHANNEL = "aiops_jobs"


def wake_workers(session: Session) -> None:
    """Tell idle workers a job is runnable. Postgres delivers it when this transaction commits."""
    session.execute(text("SELECT pg_notify(:channel, '')"), {"channel": CHANNEL})


def enqueue(session: Session, *, kind: str, task_id: int, dedupe_key: str, payload: dict[str, Any]) -> bool:
    """Insert a job unless one with the same dedupe key exists. Returns True if inserted."""
    stmt = (
        insert(Job)
        .values(
            kind=kind,
            task_id=task_id,
            payload=payload,
            dedupe_key=dedupe_key,
            max_attempts=get_settings().job_max_attempts,
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(Job.id)
    )
    inserted = session.execute(stmt).scalar() is not None
    if inserted:
        wake_workers(session)
    return inserted


def claim(session: Session, worker_id: str) -> Job | None:
    from app.services import drain

    if drain.active(session):   # ADR-206: waiting for a quiet moment to rebuild; the job starts afterwards
        return None
    # ADR-084: urgent tasks first (priority 1 before 5), then first come first served.
    job = session.scalar(
        select(Job)
        .join(Task, Task.id == Job.task_id)
        .where(Job.status == "queued", Job.run_after <= func.now())
        .order_by(Task.priority, Job.id)
        .with_for_update(of=Job, skip_locked=True)
        .limit(1)
    )
    if job is None:
        return None
    job.status = "running"
    job.attempts += 1
    job.locked_by = worker_id
    job.lease_expires_at = func.now() + timedelta(seconds=get_settings().job_lease_seconds)
    job.updated_at = func.now()
    session.flush()
    session.refresh(job)
    return job


def heartbeat(session: Session, job_id: int, worker_id: str) -> bool:
    lease = timedelta(seconds=get_settings().job_lease_seconds)
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.locked_by == worker_id, Job.status == "running")
        .values(lease_expires_at=func.now() + lease, updated_at=func.now())
    )
    session.execute(
        update(AgentRun)
        .where(AgentRun.job_id == job_id, AgentRun.status == "running")
        .values(last_heartbeat_at=func.now())
    )
    return bool(res.rowcount)  # type: ignore[attr-defined]


def _owned(job_id: int, worker_id: str | None) -> list[Any]:
    """ADR-157: a worker may only close a job it still holds. If its lease ran out, the reaper gave the job to
    another worker, and a late "done" from the first one would hide the second one's run."""
    cond = [Job.id == job_id]
    if worker_id is not None:
        cond += [Job.locked_by == worker_id, Job.status == "running"]
    return cond


def finish(session: Session, job_id: int, status: str = "done", error: str = "", *,
           worker_id: str | None = None) -> bool:
    res = session.execute(
        update(Job)
        .where(*_owned(job_id, worker_id))
        .values(status=status, last_error=error, locked_by=None, lease_expires_at=None, updated_at=func.now())
    )
    return bool(res.rowcount)  # type: ignore[attr-defined]


def defer(session: Session, job_id: int, seconds: float, reason: str, *, worker_id: str | None = None) -> bool:
    """Put a claimed job back without counting the attempt (e.g. agent at max concurrency)."""
    res = session.execute(
        update(Job)
        .where(*_owned(job_id, worker_id))
        .values(
            status="queued",
            attempts=Job.attempts - 1,
            locked_by=None,
            lease_expires_at=None,
            last_error=reason,
            run_after=func.now() + timedelta(seconds=seconds),
            updated_at=func.now(),
        )
    )
    return bool(res.rowcount)  # type: ignore[attr-defined]


def reap_expired(session: Session) -> int:
    """Recover jobs whose worker died (lease expired). ADR-007: mark the old run failed and
    requeue the job; the next attempt starts a fresh run from the last good commit."""
    expired = session.scalars(
        select(Job)
        .where(Job.status == "running", Job.lease_expires_at < func.now())
        .with_for_update(skip_locked=True)
    ).all()
    for job in expired:
        task = session.get(Task, job.task_id)
        runs = session.scalars(
            select(AgentRun).where(AgentRun.job_id == job.id, AgentRun.status == "running")
        ).all()
        for run in runs:
            run.status = "failed"
            run.error = "worker_lost: lease expired"
            run.finished_at = func.now()
            if task is not None:
                append_event(
                    session, task, "run.failed", {"error": run.error, "recovered": True},
                    run_id=run.id, provider=run.provider_id, actor_role=run.role,
                )
        if job.attempts < job.max_attempts:
            job.status = "queued"
            job.locked_by = None
            job.lease_expires_at = None
            job.last_error = "worker lost; requeued"
            job.run_after = func.now()
        else:
            job.status = "failed"
            job.last_error = "worker lost; max attempts reached"
            from app.workflows.pipeline import job_gave_up

            if job_gave_up(session, job, task, job.last_error or ""):
                pass   # ADR-181: a delivery or self-review with its own way out
            elif task is not None and task.state not in ("completed", "cancelled", "failed", "blocked", "paused"):
                from app.services.task_state import can_transition
                from app.workflows.agent_run import fail_and_retry

                if can_transition(task.state, "failed"):
                    # ADR-157: like any other platform error, the task's own automatic retry takes over.
                    task.metadata_json = {**(task.metadata_json or {}), "last_failure_kind": job.kind}
                    fail_and_retry(session, task, None, job.last_error or "", role=job.kind,
                                   error=f"worker_lost: {job.last_error}")
        if task is not None:
            append_event(session, task, "job.recovered", {"job_id": job.id, "kind": job.kind, "status": job.status})
    session.flush()
    return len(expired)
