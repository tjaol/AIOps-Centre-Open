"""Clear stopped tasks whose problem is gone, every few minutes (ADR-180).

The owner (Dec 11), on the overview's 需要注意 list and the 失败 / 阻塞 count: "有些需要留意的都已经不存在了，定时检测
定时清空". The alerts are computed from task states, so a task that stays blocked after its problem went away keeps an
alert up and keeps counting as a problem. What was on his screen:

- #34 / #40 "修复 CI：… 没能自证能用", blocked on a merge conflict: other tasks had since fixed the project's CI, its
  default branch was green again. Nothing left to fix.
- #41, a follow-up question about the cancelled #21, blocked "没有可交付的改动": main already had it.
- #37, blocked by its incubated project's token budget, was shown as "在等额度恢复，会自己继续"; it never would. The
  platform retried it every minute (3,454 times) and it was blocked again each time. See ``waiting._cap_cleared``.

``sweep`` runs from the worker once a minute and does real work at most every ``SWEEP_EVERY``. It only cancels a task
when a fact the platform can check says the problem is gone, or when the task has nothing to deliver and nobody acted
on it for ``stale_task_hours``. A task with a real problem (local CI red, a merge conflict while CI is still red, a
budget) stays, and its card says in Chinese why and what to do (``explain.py``). Every cancelled task can be brought
back with "加条件重新做" (clone), and gets a ``task.stale_cleared`` event with the rule that fired.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AppSetting, Project, Task, TaskEvent
from app.services import incubator, runtime_settings
from app.services.errors import DomainError
from app.services.events import append_event

log = logging.getLogger("aiops.stale")

SWEEP_EVERY = timedelta(minutes=10)
LAST_KEY = "stale_sweep_last"
STOPPED_STATES = ("blocked", "failed")


def _last_person_action(s: Session, task: Task) -> datetime:
    """When the task last stopped, or a person last touched it, whichever is later."""
    at = s.scalar(select(TaskEvent.created_at).where(TaskEvent.task_id == task.id,
                                                     TaskEvent.event_type == "task.state_changed")
                  .order_by(TaskEvent.id.desc()).limit(1))
    return at or task.updated_at


def _why_gone(s: Session, task: Task, project: Project | None, now: datetime) -> tuple[str, str] | None:
    """(rule, Chinese reason) when the task's problem is gone, else None."""
    from app.services import proof

    if project is None:
        return None
    meta = task.metadata_json or {}
    kind = str(meta.get("last_failure_kind") or "")

    data = incubator.record(project)
    if data and data.get("stage") == "archived":
        return "project_archived", f"自动清理：项目「{project.name}」已归档，不再继续它的任务"

    if meta.get("kind") == "ci_fix":
        try:
            green = proof.default_green(project)
        except Exception:  # noqa: BLE001 - a broken workspace must not stop the sweep of other tasks
            log.exception("checking CI of project %s failed", project.id)
            green = False
        if green:
            return "ci_green", f"自动清理：{project.default_branch} 的 CI 已经是绿的（别的任务修好了），不用修了"

    if task.state == "blocked" and kind == "no_change":
        parent_id = meta.get("follow_up_of")
        parent = s.get(Task, int(str(parent_id))) if str(parent_id or "").isdigit() else None
        if parent is not None and parent.state in ("completed", "cancelled"):
            return "follow_up_done", (f"自动清理：没有可交付的改动，追问的任务 #{parent.id} 已经结束，"
                                      f"{project.default_branch} 里已经有了需要的内容")
        hours = int(runtime_settings.get(s, "stale_task_hours") or 0)
        if hours and _last_person_action(s, task) <= now - timedelta(hours=hours):
            return "no_change_idle", f"自动清理：没有可交付的改动，{hours} 小时没人处理"
    return None


def stale_tasks(s: Session, now: datetime | None = None) -> list[tuple[Task, str, str]]:
    """The stopped tasks whose problem is gone, without changing anything (also used by tests)."""
    now = now or datetime.now(UTC)
    out: list[tuple[Task, str, str]] = []
    projects: dict[int, Project | None] = {}
    for task in s.scalars(select(Task).where(Task.state.in_(STOPPED_STATES)).order_by(Task.id).limit(500)):
        if task.project_id not in projects:
            projects[task.project_id] = s.get(Project, task.project_id)
        found = _why_gone(s, task, projects[task.project_id], now)
        if found:
            out.append((task, *found))
    return out


def _due(s: Session, now: datetime) -> bool:
    row = s.get(AppSetting, LAST_KEY)
    try:
        last = datetime.fromisoformat(str((row.value or {}).get("at"))) if row is not None else None
    except ValueError:
        last = None
    return last is None or last <= now - SWEEP_EVERY


def _mark(s: Session, now: datetime, cleared: list[int]) -> None:
    row = s.get(AppSetting, LAST_KEY)
    value: dict[str, Any] = {"at": now.isoformat(), "cleared": cleared}
    if row is None:
        s.add(AppSetting(key=LAST_KEY, value=value, updated_by="platform"))
    else:
        row.value = value
        row.updated_by = "platform"


def sweep(s: Session, now: datetime | None = None, *, force: bool = False) -> list[int]:
    """Cancel the stopped tasks whose problem is gone. Called by every worker about once a minute; one of them,
    at most every SWEEP_EVERY, does the work. Returns the ids cancelled."""
    from app.services.tasks import cancel_task

    now = now or datetime.now(UTC)
    if not s.scalar(text("SELECT pg_try_advisory_xact_lock(7, 7)")):
        return []
    if not force and not _due(s, now):
        return []
    cleared: list[int] = []
    for task, rule, reason in stale_tasks(s, now):
        try:
            with s.begin_nested():
                cancel_task(s, task.id, reason, actor="system")
                append_event(s, task, "task.stale_cleared", {"rule": rule, "reason": reason})
            cleared.append(task.id)
        except DomainError as e:
            log.warning("could not clear stale task %s: %s", task.id, e)
    _mark(s, now, cleared)
    return cleared


def last_sweep(s: Session) -> dict[str, Any]:
    row = s.get(AppSetting, LAST_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}
