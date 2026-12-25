"""What a task in an approval state is really waiting for (ADR-197).

`awaiting_approval` is the state from the moment the review passes until the merge. After the final approval
was given (by the owner, the delegate agent or the platform itself, ADR-130) the task still sits in that state
while the deliver job waits for the local CI agent (ADR-162) and merges. On Dec 12 tasks #28 and #37 were shown
under 待审批 with "waiting for human final approval" although both were approved long before and only waited
for the local CI agent, which was not running; the owner could not find anything to approve.

    approval   a decision is pending (final / plan / breakdown / escalation / tool call): someone must decide
    local_ci   approved; the local CI agent has not passed the commit yet; merges by itself when it does
    merge      approved and checked (or no CI gate): the deliver job is merging
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Approval, Task

APPROVAL_STATES = ("awaiting_approval", "awaiting_tool_approval")
WaitKind = Literal["approval", "local_ci", "merge", "confirm"]


def _kind(task: Task, pending: bool, latest: tuple[str, str, dict[str, Any]] | None) -> WaitKind | None:
    if task.state not in APPROVAL_STATES:
        return None
    if pending or task.state == "awaiting_tool_approval" or latest is None:
        return "approval"
    category, status, snapshot = latest
    if category != "final" or status != "approved":
        return "approval"
    sha = str((snapshot or {}).get("commit_sha") or "")
    meta = task.metadata_json or {}
    if sha and meta.get("local_ci_passed") != sha and meta.get("local_ci_waiting") == sha:
        return "local_ci"
    return "merge"


def for_tasks(db: Session, tasks: Iterable[Task]) -> dict[int, WaitKind]:
    """{task id: "approval" | "local_ci" | "merge"} for the tasks in an approval state; others are left out."""
    tasks = list(tasks)
    out: dict[int, WaitKind] = {   # ADR-265: 开工前确认 is asked, or being drawn
        t.id: "confirm" for t in tasks
        if t.state == "ready" and ((t.metadata_json or {}).get("align") or {}).get("state") == "asking"}
    wanted = {t.id: t for t in tasks if t.state in APPROVAL_STATES}
    if not wanted:
        return out
    ids = list(wanted)
    pending = set(db.scalars(select(Approval.task_id).where(Approval.task_id.in_(ids), Approval.status == "pending")))
    newest = (select(Approval.task_id, func.max(Approval.id).label("id"))
              .where(Approval.task_id.in_(ids)).group_by(Approval.task_id).subquery())
    latest = {tid: (cat, status, snap) for tid, cat, status, snap in db.execute(
        select(Approval.task_id, Approval.category, Approval.status, Approval.snapshot)
        .join(newest, newest.c.id == Approval.id))}
    for tid, task in wanted.items():
        kind = _kind(task, tid in pending, latest.get(tid))
        if kind:
            out[tid] = kind
    return out


def approved_count(db: Session) -> int:
    """Tasks in awaiting_approval that need no decision any more (local_ci + merge): the overview moves them
    out of 待批, the same as the board moves them out of the 待审批 column."""
    tasks = list(db.scalars(select(Task).where(Task.state == "awaiting_approval")))
    return sum(1 for kind in for_tasks(db, tasks).values() if kind != "approval")


def local_ci_task_ids(db: Session) -> list[int]:
    tasks = list(db.scalars(select(Task).where(Task.state == "awaiting_approval").order_by(Task.id)))
    return [tid for tid, kind in for_tasks(db, tasks).items() if kind == "local_ci"]


def approved_reason(by_platform: bool) -> str:
    """The task's reason once its final approval is given: nobody is asked for anything any more."""
    return ("审批已由平台自动通过，正在合并" if by_platform else "已批准，正在合并") + "（不用你操作）"


def local_ci_reason(sha: str, agent: dict[str, Any], *, pull_request: bool = False) -> str:
    """The task's reason while the delivery waits for the local CI agent; says how to bring the agent back."""
    head = f"已批准，等本机 CI 检查 {sha[:8]}，通过后自动{'开 PR' if pull_request else '合并'}"
    if agent.get("online"):
        return head + "（不用你操作）"
    away = agent.get("minutes_away")
    gone = (f"已经 {away} 分钟没出现" if agent.get("last_seen") and away is not None else "没有连上平台")
    return f"{head}；本机 CI 代理{gone}：在安装目录双击「本机CI.cmd」，它会在后台运行并开机自启"
