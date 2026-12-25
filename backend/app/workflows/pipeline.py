"""Persistent develop -> test -> independent review -> human approval workflow (spec §4, §7, §13).

Each step is a separate queued job. Nothing waits in memory for a human: when a task
needs approval the job ends and the task sits in `awaiting_approval` in the database.

The steps live in their own modules: common (shared helpers), agent_run (running one agent),
develop (developer / tester / fixer), review, deliver, plan (goal breakdown). This module dispatches
jobs to them and re-exports their names, so `from app.workflows.pipeline import ...` keeps working.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import update

from app.db import session_scope
from app.models import AgentRun, Job, Task
from app.services.events import append_event
from app.workers import queue
from app.workflows.agent_run import (  # noqa: F401
    CANCEL_POLL_SECONDS,
    TOOL_APPROVAL_POLL_SECONDS,
    _auto_retry,
    _drive,
    _fail_run,
    _resolve_adapter,
    _run_adapter,
    _tool_approval,
    _tool_target_hash,
    _watch_cancel,
    fail_and_retry,
)
from app.workflows.align import execute_align
from app.workflows.common import (  # noqa: F401
    CODE_ROLES,
    STOP_STATES,
    Deferred,
    StreamOutcome,
    _is_document,
    _now,
    _remember_resume,
    _simulated_runs,
    _store_artifact,
    _task_snapshot,
    _usage_blocked,
    approval_target_hash,
    latest_dev_run,
    supersede_pending,
)
from app.workflows.delegate import execute_delegate
from app.workflows.deliver import (  # noqa: F401
    _deliver_blocked,
    _deliver_locked,
    _delivered,
    _pr_body,
    _pr_delivery,
    _publish_pull_request,
    execute_deliver,
)
from app.workflows.develop import (  # noqa: F401
    ASSIST_INSTRUCTIONS,
    TEST_PATH,
    _advance_after_code,
    _non_test_changes,
    assist_enabled,
    choose_assistant,
    execute_assist,
    execute_develop,
)
from app.workflows.machine import execute_machine
from app.workflows.plan import breakdown_target_hash, execute_plan  # noqa: F401
from app.workflows.reflect import execute_reflect
from app.workflows.review import (  # noqa: F401
    _gap_checklist,
    _gap_items,
    _request_final_approval,
    challenge_enabled,
    challenger_instructions,
    execute_review,
)

log = logging.getLogger(__name__)


HANDLERS = {"develop": execute_develop, "review": execute_review, "deliver": execute_deliver, "plan": execute_plan,
            "assist": execute_assist, "delegate": execute_delegate, "reflect": execute_reflect,
            "machine": execute_machine, "align": execute_align}


def execute_job(job: Job) -> None:
    HANDLERS[job.kind](job)


# ADR-136: steps that only re-run work. A platform error in one is retried, never shown as a failure at once.
RECOVERABLE_JOBS = ("develop", "review", "plan", "assist", "delegate", "machine")
JOB_RETRY_DELAY_SECONDS = 30


def _self_repair(s: Any, task: Task | None, kind: str, error: str, trace: str) -> int | None:
    """ADR-163: count the platform error; from its second time on, the platform's own fix task."""
    from app.services import selfrepair

    try:
        with s.begin_nested():
            return selfrepair.report(s, task=task, job_kind=kind, error=error, trace=trace)
    except Exception:  # noqa: BLE001 - the failure itself must still be recorded
        log.exception("self-repair report failed")
        return None


def job_gave_up(s: Any, job: Job, task: Task | None, error: str) -> bool:
    """ADR-181: a job is given up for good (platform error, or its worker lost too often). Jobs whose task cannot
    simply be failed get their own way out here; True when handled, so the caller does not fail the task.
      - deliver: the task waits in awaiting_approval, which cannot go to failed; it is blocked as a failed
        delivery instead, so the owner sees why and its retry repeats only the delivery.
      - align: the task waits in ready for a sketch that will not come; it starts without one.
      - reflect: the task already ended; its self-review must not stay "being written" for ever."""
    if task is None:
        return False
    if job.kind == "deliver":
        from app.workflows.deliver import block_stranded

        return block_stranded(s, task, error)
    if job.kind == "align":   # ADR-265: the sketch is a help; without it the work starts as it used to
        from app.services import align

        if align.record(task).get("state") == "drafting":
            align.go(s, task, "no_sketch")
        return True
    if job.kind == "reflect":
        from sqlalchemy import select

        from app.models import TaskRetro

        retro = s.scalar(select(TaskRetro).where(TaskRetro.task_id == task.id))
        if retro is not None and retro.reflection_status == "pending":
            retro.reflection_status = "failed"
            retro.reflection = f"写复盘时平台出错：{error[:300]}"
        return True
    return False


def mark_job_failed(job_id: int, error: str, *, worker_id: str | None = None, trace: str = "") -> None:
    """A platform error (not an agent failure) aborted the job. ADR-136: a recoverable step is queued again
    (up to the job's attempts); only then is the task failed, and the task's own automatic retry takes over,
    telling the next attempt what went wrong."""
    with session_scope() as s:
        job = s.get(Job, job_id, with_for_update=True)
        if job is None:
            return
        if worker_id is not None and (job.locked_by != worker_id or job.status != "running"):
            log.warning("job %s failed here after its lease was lost; left to the worker that holds it", job_id)
            return   # ADR-157: another worker owns this job now
        s.execute(
            update(AgentRun)
            .where(AgentRun.job_id == job_id, AgentRun.status == "running")
            .values(status="failed", error=f"platform_error: {error[:1000]}", finished_at=_now())
        )
        task = s.get(Task, job.task_id)
        live = task is not None and task.state not in ("completed", "cancelled", "failed", "blocked", "paused")
        fix_id = _self_repair(s, task, job.kind, error, trace)
        # A platform error seen before (it has a fix task) is a bug in the code: the same step would fail the
        # same way, so it is not queued again.
        if live and task is not None and job.kind in RECOVERABLE_JOBS and job.attempts < job.max_attempts \
                and fix_id is None:
            job.status = "queued"
            job.locked_by = None
            job.lease_expires_at = None
            job.last_error = f"retrying after platform error: {error[:3000]}"
            job.run_after = _now() + timedelta(seconds=JOB_RETRY_DELAY_SECONDS * job.attempts)
            job.updated_at = _now()
            append_event(s, task, "job.retried", {"job_id": job.id, "kind": job.kind, "attempt": job.attempts,
                                                   "of": job.max_attempts, "error": error[:500]})
            return
        queue.finish(s, job_id, "failed", error[:4000])
        if job_gave_up(s, job, task, f"{error[:500]}" + (f"｜平台已建修复任务 #{fix_id}" if fix_id else "")):
            return
        if live and task is not None:
            meta = dict(task.metadata_json)
            meta["last_failure_kind"] = job.kind
            reason = f"platform error in {job.kind}: {error[:500]}"
            if fix_id is not None:
                from app.services import selfrepair

                where = selfrepair.signature(error, trace)[1]
                meta["platform_defect"] = {"fix_task_id": fix_id, "where": where}
                reason += (f"｜重试解决不了：这是平台代码的缺陷（{where}）。平台已建修复任务 #{fix_id}，"
                           "它修好并合并、重建后，再点这里的“重试”。")
            else:
                meta.pop("platform_defect", None)
            task.metadata_json = meta
            try:
                fail_and_retry(s, task, None, reason, role=job.kind,
                               error=f"platform_error: {error[:1500]}")
            except Exception:  # noqa: BLE001 - keep the failure record even if the state is odd
                log.exception("could not mark task %s failed", task.id)
