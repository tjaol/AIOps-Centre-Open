"""Task and approval commands used by the API. All state changes go through task_state.transition."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.token import current_actor
from app.config import get_settings
from app.models import AgentInstance, AgentRun, Approval, Job, Project, Review, Task, TaskDependency
from app.services import align, approval_policy, dag, gitrepo, incubator, limits, rehearsal, runtime_settings
from app.services.assignment import assign_manual, ensure_assignments, ensure_planner
from app.services.audit import audit
from app.services.errors import Conflict, DomainError, NotFound
from app.services.events import append_event
from app.services.task_state import TERMINAL, transition
from app.services.waiting_on import approved_reason
from app.workers import queue

EDITABLE_STATES = {"draft", "ready", "blocked", "failed"}
PAUSED_EDITABLE = {"title", "description", "acceptance_criteria"}


def get_task(session: Session, task_id: int, *, lock: bool = False) -> Task:
    task = session.get(Task, task_id, with_for_update=lock)
    if task is None:
        raise NotFound(f"task {task_id} not found", code="not_found")
    return task


def task_dict(task: Task) -> dict[str, Any]:
    return {c.name: getattr(task, c.name) for c in Task.__table__.columns}


def create_task(session: Session, data: dict[str, Any]) -> Task:
    project = session.get(Project, data["project_id"])
    if project is None:
        raise NotFound("project not found", code="not_found")
    submit = data.pop("submit", True)
    depends_on = data.pop("depends_on", []) or []
    dev_id = data.pop("developer_agent_id", None)
    rev_id = data.pop("reviewer_agent_id", None)
    limits.check_task_budget_fields(data.get("metadata_json") or {})
    if (data.get("metadata_json") or {}).get("machines"):   # ADR-204: machines from the 算力 page only
        from app.services import task_machines

        data["metadata_json"] = {**data["metadata_json"],
                                 "machines": task_machines.check_ids(session, list(data["metadata_json"]["machines"]))}
    task = Task(**data, state="ready" if submit else "draft")
    session.add(task)
    session.flush()
    append_event(session, task, "task.created", {"title": task.title, "state": task.state})
    dag.set_dependencies(session, task, depends_on)
    if dev_id or rev_id:
        assign_manual(session, task, developer_agent_id=dev_id, reviewer_agent_id=rev_id)
    audit(session, action="task.create", target_type="task", target_id=task.id, after=task_dict(task))
    return task


def create_from_chat(session: Session, conv: Any, *, title: str, commit_sha: str, base_sha: str,
                     actor: str = "admin") -> Task:
    """ADR-224 一键交付: a task from what the chat agent already changed in its conversation's worktree. Its first
    run tests that commit instead of writing code; the review, approval and merge / pull request follow as for
    any task, and review findings go back to the same agent."""
    from app.models import ConversationMessage

    asks = [t for t in session.scalars(select(ConversationMessage.text).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner")
        .order_by(ConversationMessage.id.desc()).limit(12))][::-1]
    description = "在「指令与回答」对话里和 Agent 一起改好的。主人在对话里的要求：\n" + \
        "\n".join(f"- {(t or '').strip()[:500]}" for t in asks if (t or "").strip())
    task = create_task(session, {
        "project_id": conv.project_id, "title": title[:300], "description": description[:20_000],
        "metadata_json": {"conversation_id": conv.id, "source": "chat", "chat_commit": commit_sha,
                          "chat_base": base_sha},
        "developer_agent_id": conv.developer_agent_id, "reviewer_agent_id": conv.reviewer_agent_id,
    })
    audit(session, action="task.from_chat", target_type="task", target_id=task.id,
          after={"conversation_id": conv.id, "commit": commit_sha, "actor": actor})
    return start_task(session, task.id)


def update_task(session: Session, task_id: int, expected_version: int, changes: dict[str, Any]) -> Task:
    task = get_task(session, task_id, lock=True)
    if task.version != expected_version:
        raise Conflict(f"task version is {task.version}, expected {expected_version}", code="version_conflict")
    if task.state == "paused":
        # ADR-129: while paused only the words can change; the next run reads them on resume.
        locked = sorted(set(changes) - PAUSED_EDITABLE)
        if locked:
            raise Conflict(f"while paused only title, description and acceptance criteria can change "
                           f"(not {', '.join(locked)})", code="not_editable")
    elif task.state not in EDITABLE_STATES:
        raise Conflict(f"task cannot be edited in state {task.state}", code="not_editable")
    if changes.get("metadata_json") is not None:
        limits.check_task_budget_fields(changes["metadata_json"])
    before = task_dict(task)
    depends_on = changes.pop("depends_on", None)
    new_state = changes.pop("state", None)
    for key, value in changes.items():
        setattr(task, key, value)
    if depends_on is not None:
        dag.set_dependencies(session, task, depends_on)
    task.version += 1
    task.updated_at = datetime.now(UTC)
    session.flush()
    if new_state and new_state != task.state:
        if new_state not in ("draft", "ready"):
            raise Conflict("only draft/ready can be set directly; use the action endpoints", code="illegal_transition")
        transition(session, task, new_state, actor="admin")
    append_event(session, task, "task.updated", {"fields": sorted(changes.keys())})
    audit(session, action="task.update", target_type="task", target_id=task.id, before=before, after=task_dict(task))
    return task


def assign(session: Session, task_id: int, developer_agent_id: str | None, reviewer_agent_id: str | None) -> Task:
    task = get_task(session, task_id, lock=True)
    if task.state not in EDITABLE_STATES:
        raise Conflict(f"cannot reassign in state {task.state}", code="not_editable")
    assign_manual(session, task, developer_agent_id=developer_agent_id, reviewer_agent_id=reviewer_agent_id)
    audit(session, action="task.assign", target_type="task", target_id=task.id,
          after={"developer": developer_agent_id, "reviewer": reviewer_agent_id})
    return task


def start_task(session: Session, task_id: int) -> Task:
    task = get_task(session, task_id, lock=True)
    if task.state in ("queued", "running", "awaiting_tool_approval", "reviewing", "rework", "awaiting_approval"):
        return task  # idempotent: already started
    if task.state == "draft":
        transition(session, task, "ready", actor="admin")
    if task.state != "ready":
        raise Conflict(f"cannot start a task in state {task.state}", code="illegal_transition")
    stopped = incubator.start_refusal(session, task.project_id)   # ADR-148: frozen / archived projects
    if stopped:
        raise Conflict(stopped, code="incubation_stopped")
    unmet = dag.unmet_dependencies(session, task)
    if unmet:
        if auto_starts(task):
            # Starts by itself once the last dependency completes (ADR-071); nothing to do yet.
            append_event(session, task, "task.waiting_for_dependencies", {"unmet": unmet})
            return task
        raise Conflict(f"dependencies not completed: {unmet}", code="dependencies_unmet")
    rehearsal.on_start(session, task)   # ADR-183: 开工前预演 (shadow mode only records)
    if "start_at" in task.metadata_json:   # started (by hand or on time): the schedule is used up (ADR-087)
        task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "start_at"}
    if align.hold(session, task):   # ADR-265: the owner sees what is going to be made first; it stays `ready`
        return task
    if is_goal(task):
        return _start_planning(session, task, "start", [])
    dev, rev = ensure_assignments(session, task)
    if dev is None or rev is None:
        transition(session, task, "blocked",
                   reason="independent reviewer unavailable" if dev else "no developer available")
        return task
    if plan_required(task, session) and not _plan_approved(session, task, dev, rev):
        return task  # waiting in the approval inbox; approving it starts the task
    transition(session, task, "queued", reason="started", actor="admin")
    queue.enqueue(session, kind="develop", task_id=task.id, dedupe_key=f"develop:{task.id}:start:{task.version}",
                  payload={"cycle": 1})
    audit(session, action="task.start", target_type="task", target_id=task.id)
    return task


# --------------------------------------------------------------------------- goals (ADR-030)


def auto_starts(task: Task) -> bool:
    """metadata_json.auto_start: start this task by itself when its dependencies complete (ADR-071)."""
    return bool(task.metadata_json.get("auto_start"))


def start_ready_dependents(session: Session, done: Task) -> list[int]:
    """After `done` completed: start every auto-start task that waited on it and now has nothing unmet.
    A task that cannot start (no agent, budget, plan approval) is handled by start_task as usual (blocked or
    waiting in the inbox); an error on one dependent never undoes the completion of `done`."""
    if on_hold(session):
        return []   # stopped from the overview (ADR-083); a person starts them after "resume all"
    waiting = session.scalars(
        select(Task).join(TaskDependency, TaskDependency.task_id == Task.id)
        .where(TaskDependency.depends_on_task_id == done.id, Task.state == "ready").order_by(Task.priority, Task.id)
    ).all()
    started = []
    for dep in waiting:
        if not auto_starts(dep) or dag.unmet_dependencies(session, dep):
            continue
        try:
            with session.begin_nested():
                start_task(session, dep.id)
                append_event(session, dep, "task.auto_started", {"after_task_id": done.id})
            started.append(dep.id)
        except DomainError as e:
            append_event(session, dep, "task.auto_start_failed", {"after_task_id": done.id, "error": str(e)})
    return started


def _start_all(session: Session, ids: list[int], *, after: int) -> None:
    """Start each task (those with unmet dependencies just wait, ADR-071); one failure never stops the rest."""
    for tid in ids:
        sub = session.get(Task, tid)
        try:
            with session.begin_nested():
                start_task(session, tid)
                if sub is not None:
                    append_event(session, sub, "task.auto_started", {"after_task_id": after})
        except DomainError as e:
            if sub is not None:
                append_event(session, sub, "task.auto_start_failed", {"after_task_id": after, "error": str(e)})


def is_goal(task: Task) -> bool:
    return task.metadata_json.get("kind") == "goal"


def is_document(task: Task) -> bool:
    """A non-code task (ADR-036): the deliverable is files under deliverables/task-<id>/."""
    return task.metadata_json.get("kind") == "document"


def _start_planning(session: Session, task: Task, why: str, feedback: list[str]) -> Task:
    planner = ensure_planner(session, task)
    if planner is None:
        if task.state != "blocked":
            transition(session, task, "blocked", reason="no planner available")
        return task
    if task.state != "rework":
        transition(session, task, "queued", reason=f"planning ({why})", actor="admin")
    rounds = int(task.metadata_json.get("plan_rounds", 0)) + 1
    meta = dict(task.metadata_json)
    meta["plan_rounds"] = rounds
    meta.pop("last_failure_kind", None)
    task.metadata_json = meta
    queue.enqueue(session, kind="plan", task_id=task.id, dedupe_key=f"plan:{task.id}:{why}:{task.version}",
                  payload={"round": rounds, "feedback": feedback})
    audit(session, action=f"task.{why}", target_type="task", target_id=task.id)
    return task


def _create_subtasks(session: Session, goal: Task, snapshot: dict[str, Any]) -> list[int]:
    """Approving a breakdown creates its subtasks (ready, not started) with their dependencies."""
    ids: list[int] = []
    for st in snapshot.get("subtasks") or []:
        sub = create_task(session, {
            "project_id": goal.project_id, "title": st["title"], "description": st.get("description", ""),
            "acceptance_criteria": list(st.get("acceptance_criteria") or []), "priority": goal.priority,
            "max_review_cycles": goal.max_review_cycles,
            "metadata_json": {"parent_goal_id": goal.id,
                              # A goal sent with "start automatically" hands that on (ADR-071).
                              **{k: True for k in ("auto_start", "challenge") if goal.metadata_json.get(k)},
                              # ADR-130: no approval in between, so each subtask starts after its dependencies.
                              **({"auto_start": True} if approval_policy.hands_off(session) else {}),
                              **({"mock_scenario": goal.metadata_json["mock_scenario"]}
                                 if goal.metadata_json.get("mock_scenario") else {})},
            "depends_on": [ids[d] for d in st.get("depends_on") or []] + dag.dependency_ids(session, goal.id),
        })
        ids.append(sub.id)
    return ids


# --------------------------------------------------------------------------- plan approval (ADR-023)


def plan_required(task: Task, session: Session | None = None) -> bool:
    override = task.metadata_json.get("require_plan_approval")
    if override is not None:
        return bool(override)
    if session is not None:
        return bool(runtime_settings.get(session, "require_plan_approval"))
    return get_settings().require_plan_approval


def plan_snapshot(session: Session, task: Task, dev: AgentInstance, rev: AgentInstance) -> dict[str, Any]:
    """What the human approves: the work, who does it, who checks it, against what. Cost is not
    estimated (no provider gives a reliable pre-run estimate), so it is shown as unknown."""
    return {
        "title": task.title, "description": task.description, "acceptance_criteria": list(task.acceptance_criteria),
        "priority": task.priority, "max_review_cycles": task.max_review_cycles,
        "depends_on": dag.dependency_ids(session, task.id),
        "developer": {"agent_id": dev.id, "provider": dev.provider_id, "adapter": dev.adapter},
        "reviewer": {"agent_id": rev.id, "provider": rev.provider_id, "adapter": rev.adapter},
        "estimated_cost": None, "task_version": task.version,
    }


def _plan_hash(task_id: int, snapshot: dict[str, Any]) -> str:
    return gitrepo.diff_hash(f"plan:{task_id}:" + json.dumps(snapshot, sort_keys=True, default=str))


def _plan_approved(session: Session, task: Task, dev: AgentInstance, rev: AgentInstance) -> bool:
    """True when the current plan was approved; otherwise make sure exactly one pending plan
    approval for the current plan exists (older ones are superseded) and return False."""
    snapshot = plan_snapshot(session, task, dev, rev)
    target = _plan_hash(task.id, snapshot)
    plans = session.scalars(select(Approval).where(Approval.task_id == task.id, Approval.category == "plan")).all()
    if any(a.status == "approved" and a.target_hash == target for a in plans):
        return True
    if any(a.status == "pending" and a.target_hash == target for a in plans):
        return False
    for a in plans:
        if a.status == "pending":
            a.status = "superseded"
            a.decided_at = datetime.now(UTC)
            a.decision_reason = "task or assignment changed"
            append_event(session, task, "approval.superseded", {"approval_id": a.id, "reason": a.decision_reason})
    verdict = approval_policy.judge(session, "plan", task)
    appr = Approval(task_id=task.id, category="plan", target_hash=target,
                    snapshot={**snapshot, "policy": verdict.as_dict()})
    session.add(appr)
    session.flush()
    if not verdict.major:
        # ADR-130: a small version; recorded as approved by the platform and started right away.
        _mark_auto_approved(session, appr, task, verdict)
        return True
    _delegate(session, appr, task)
    task.state_reason = "waiting for plan approval"
    append_event(session, task, "approval.requested", {"approval_id": appr.id, "category": "plan",
                                                      "target_hash": target})
    return False


def pause_task(session: Session, task_id: int) -> Task:
    task = get_task(session, task_id, lock=True)
    if task.state == "paused":
        return task
    if task.state not in ("queued", "rework", "running", "awaiting_tool_approval", "reviewing"):
        raise Conflict(f"cannot pause a task that is {task.state}", code="illegal_transition")
    meta = dict(task.metadata_json)
    meta["paused_from"] = task.state
    meta.pop("paused_resume", None)
    # A running agent run is stopped at its next safe point by the worker, which then records the
    # step to redo in metadata.paused_resume (app/workflows/common.py, _remember_resume).
    task.metadata_json = meta
    session.execute(update(Job).where(Job.task_id == task.id, Job.status == "queued").values(status="held"))
    transition(session, task, "paused", actor="admin")
    audit(session, action="task.pause", target_type="task", target_id=task.id)
    return task


def _step_left(session: Session, task: Task) -> bool:
    """Something still carries the paused task's next step: a job, a run that is stopping, or its machines."""
    return bool(
        session.scalar(select(Job.id).where(Job.task_id == task.id, Job.status.in_(("held", "queued", "running")),
                                            Job.kind.not_in(("reflect", "delegate"))).limit(1))
        or session.scalar(select(AgentRun.id).where(AgentRun.task_id == task.id, AgentRun.status == "running").limit(1))
        or (task.metadata_json.get("machine_run") or {}).get("active"))


def _lost_step(session: Session, task: Task) -> dict[str, Any]:
    """ADR-251: nothing is left of a paused task's next step (its job was given up while it was paused, or stopped
    between two steps). Work it out from the record, so resume always goes on instead of "still stopping"."""
    if is_goal(task):
        feedback = list(task.metadata_json.get("plan_feedback") or [])
        return {"kind": "plan", "payload": {"round": 1, "feedback": feedback}}
    cycle = max(task.review_cycle, 1)
    run = session.scalar(select(AgentRun).where(
        AgentRun.task_id == task.id, AgentRun.role.in_(("developer", "tester", "fixer")),
        AgentRun.status == "succeeded").order_by(AgentRun.id.desc()).limit(1))
    last = _last_review(session, task.id)
    if last is not None and last.verdict != "pass" and (run is None or run.commit_sha == last.reviewed_commit_sha):
        return {"kind": "develop", "payload": {"cycle": cycle, "review_id": last.id}}
    if run is not None and run.commit_sha and run.tests_passed:
        return {"kind": "review", "payload": {"developer_run_id": run.id, "cycle": run.cycle}}
    return {"kind": "develop", "payload": {"cycle": cycle}}


def resume_task(session: Session, task_id: int) -> Task:
    task = get_task(session, task_id, lock=True)
    if task.state != "paused":
        raise Conflict("task is not paused", code="illegal_transition")
    paused_from = task.metadata_json.get("paused_from", "queued")
    plan = task.metadata_json.get("paused_resume")
    if not plan and not _step_left(session, task):
        plan = _lost_step(session, task)
    if paused_from in ("queued", "rework") and not plan:
        session.execute(update(Job).where(Job.task_id == task.id, Job.status == "held").values(status="queued"))
        queue.wake_workers(session)
        transition(session, task, paused_from, actor="admin", reason="resumed")
    else:
        busy = session.scalar(select(AgentRun.id).where(AgentRun.task_id == task.id, AgentRun.status == "running")
                              .limit(1))
        held = session.scalars(select(Job).where(Job.task_id == task.id, Job.status == "held")).all()
        if busy is None and not plan and held:
            # Paused before the worker picked the step up: just release it.
            session.execute(update(Job).where(Job.task_id == task.id, Job.status == "held").values(status="queued"))
            queue.wake_workers(session)
            transition(session, task, "queued", actor="admin", reason="resumed")
            if any(j.kind == "review" for j in held):
                transition(session, task, "running", actor="admin", reason="resume review")
                transition(session, task, "reviewing", actor="admin", reason="resume review")
            audit(session, action="task.resume", target_type="task", target_id=task.id)
            return task
        if busy is not None or not plan:
            raise Conflict("the current run is still stopping; try resume again in a few seconds",
                           code="still_stopping")
        meta = dict(task.metadata_json)
        meta.pop("paused_resume", None)
        task.metadata_json = meta
        transition(session, task, "queued", actor="admin", reason=f"resumed ({plan['kind']})")
        key = f"{plan['kind']}:{task.id}:resume:{task.version}"
        if plan["kind"] == "review":
            transition(session, task, "running", actor="admin", reason="resume review")
            transition(session, task, "reviewing", actor="admin", reason="resume review")
        queue.enqueue(session, kind=plan["kind"], task_id=task.id, dedupe_key=key, payload=plan["payload"])
    audit(session, action="task.resume", target_type="task", target_id=task.id)
    return task


def cancel_task(session: Session, task_id: int, reason: str = "", *, actor: str = "admin") -> Task:
    task = get_task(session, task_id, lock=True)
    if task.state == "cancelled":
        return task
    if task.state in TERMINAL:
        raise Conflict(f"task already {task.state}", code="illegal_transition")
    session.execute(
        update(Job).where(Job.task_id == task.id, Job.status.in_(["queued", "held"])).values(status="cancelled")
    )
    for appr in session.scalars(select(Approval).where(Approval.task_id == task.id, Approval.status == "pending")):
        appr.status = "cancelled"
        appr.decided_at = datetime.now(UTC)
    # Running runs observe the cancelled state between events and call adapter.cancel_run.
    transition(session, task, "cancelled", reason=reason or "cancelled by user", actor=actor)
    if actor == "system":
        audit(session, action="task.cancel", target_type="task", target_id=task.id,
              actor_type="system", actor_id="platform")
    else:
        audit(session, action="task.cancel", target_type="task", target_id=task.id)
    return task


# A task can be removed once nothing is working on it (ADR-129). Queued / running / reviewing / waiting
# tasks must be cancelled first, so a worker never finds its task gone mid-run.
DELETABLE_STATES = {"draft", "ready", "blocked", "failed", "completed", "cancelled"}


def delete_task(session: Session, task_id: int) -> dict[str, Any]:
    """Delete a task with its runs, reviews, events and approvals. The audit log keeps a copy of the task."""
    task = get_task(session, task_id, lock=True)
    if task.state not in DELETABLE_STATES:
        raise Conflict(f"cancel the task first (state is {task.state})", code="not_deletable")
    if session.scalar(select(AgentRun.id).where(AgentRun.task_id == task.id, AgentRun.status == "running").limit(1)):
        raise Conflict("a run of this task is still running; wait for it or cancel the task", code="not_deletable")
    if session.scalar(select(Job.id).where(Job.task_id == task.id, Job.status == "running").limit(1)):
        raise Conflict("a job of this task is still running; wait a moment and try again", code="not_deletable")
    waiting = list(session.scalars(
        select(Task).join(TaskDependency, TaskDependency.task_id == Task.id)
        .where(TaskDependency.depends_on_task_id == task.id, Task.state.not_in(TERMINAL)).order_by(Task.id)
    ))
    if waiting:
        ids = " ".join(f"#{t.id}" for t in waiting)
        raise Conflict(f"tasks {ids} depend on this one; cancel or delete them, or edit their dependencies first",
                       code="has_dependents")
    snapshot = task_dict(task)
    session.delete(task)
    audit(session, action="task.delete", target_type="task", target_id=task_id, before=snapshot)
    session.flush()
    return {"id": task_id, "deleted": True}


def _last_review(session: Session, task_id: int) -> Review | None:
    return session.scalar(select(Review).where(Review.task_id == task_id).order_by(Review.id.desc()).limit(1))


def retry_task(session: Session, task_id: int, feedback: list[dict[str, Any]] | None = None) -> Task:
    """`feedback`: extra findings for the developer's next round (ADR-179: the owner's added conditions)."""
    task = get_task(session, task_id, lock=True)
    if task.state not in ("failed", "blocked"):
        raise Conflict(f"only failed/blocked tasks can be retried (state is {task.state})", code="illegal_transition")
    kind = task.metadata_json.get("last_failure_kind", "")
    if kind in ("delivery_failed", "local_ci_error"):
        # Push / pull request failed after approval: repeat only the delivery, with the same approval (ADR-033).
        # The local CI agent's machine broke (ADR-162): the delivery runs the same commit through CI again.
        appr = session.scalar(select(Approval).where(
            Approval.task_id == task.id, Approval.category == "final", Approval.status == "approved",
        ).order_by(Approval.id.desc()).limit(1))
        if appr is None:
            raise Conflict("no approved delivery to retry", code="illegal_transition")
        transition(session, task, "awaiting_approval", reason="重新交付：" + approved_reason(False), actor="admin")
        queue.enqueue(session, kind="deliver", task_id=task.id, dedupe_key=f"deliver:{appr.id}:retry:{task.version}",
                      payload={"approval_id": appr.id})
        audit(session, action="task.retry", target_type="task", target_id=task.id, after={"kind": kind})
        return task
    if is_goal(task):
        return _start_planning(session, task, "retry", list(task.metadata_json.get("plan_feedback") or []))
    last_run = task.metadata_json.get("machine_run") or {}
    if kind in ("machine_unreachable", "machine") and isinstance(last_run, dict) and last_run.get("run_id"):
        # ADR-204: the machines could not be reached (or the report step broke): only the machine stage again
        transition(session, task, "queued", reason="重试：在机器上重新运行", actor="admin")
        queue.enqueue(session, kind="machine", task_id=task.id, dedupe_key=f"machine:retry:{task.id}:{task.version}",
                      payload={"mode": "start", "run_id": last_run["run_id"], "cycle": last_run.get("cycle") or 1})
        audit(session, action="task.retry", target_type="task", target_id=task.id, after={"kind": kind})
        return task
    dev, rev = ensure_assignments(session, task)
    if dev is None or rev is None:
        raise Conflict("independent reviewer unavailable", code="reviewer_unavailable")
    for appr in session.scalars(select(Approval).where(
            Approval.task_id == task.id, Approval.status == "pending", Approval.category == "escalation")):
        appr.status = "cancelled"
        appr.decided_at = datetime.now(UTC)
    payload: dict[str, Any]
    if kind == "review":
        dev_run = session.scalar(select(AgentRun).where(
            AgentRun.task_id == task.id, AgentRun.role.in_(("developer", "tester", "fixer")),
            AgentRun.status == "succeeded"
        ).order_by(AgentRun.id.desc()).limit(1))
        if dev_run is None:
            raise Conflict("no developer run to review", code="illegal_transition")
        transition(session, task, "queued", reason="retry review", actor="admin")
        transition(session, task, "running", reason="retry review", actor="admin")
        transition(session, task, "reviewing", reason="retry review", actor="admin")
        queue.enqueue(session, kind="review", task_id=task.id, dedupe_key=f"review:{dev_run.id}:retry:{task.version}",
                      payload={"developer_run_id": dev_run.id, "cycle": task.review_cycle})
    else:
        last = _last_review(session, task.id)
        fresh = ("merge_conflict", "merge_tests_failed", "no_change")   # ADR-165: no_change starts from the branch
        if kind in ("max_cycles", *fresh):
            next_cycle = task.review_cycle + 1
        else:
            next_cycle = max(task.review_cycle, 1)
        task.max_review_cycles = max(task.max_review_cycles, next_cycle)
        payload = {"cycle": next_cycle, "fresh": kind in fresh}
        if last is not None and last.verdict != "pass" and kind not in fresh:
            payload["review_id"] = last.id
        if kind == "local_ci_failed":   # ADR-162: red on the owner's machine; the developer gets the log
            payload["cycle"] = next_cycle = task.review_cycle + 1
            task.max_review_cycles = max(task.max_review_cycles, next_cycle)
            payload["human_feedback"] = [{
                "severity": "major", "file": "scripts/ci.sh", "line": None,
                "summary": "The local CI (bash scripts/ci.sh on the owner's machine, a clean checkout, normal user) "
                           "failed on this commit, so it was not merged. Last part of the log:\n"
                           + str(task.metadata_json.get("local_ci_log") or "")[-3000:],
                "suggestion": "Fix the cause so scripts/ci.sh passes from a clean checkout. "
                              "Do not weaken or skip tests.",
            }]
        if kind == "usage_limit" and task.metadata_json.get("blocked_payload"):
            payload = dict(task.metadata_json["blocked_payload"])  # the develop job that was not started
        if feedback:
            payload["human_feedback"] = [*(payload.get("human_feedback") or []), *feedback]
        transition(session, task, "queued", reason=f"retry ({kind or 'manual'})", actor="admin")
        queue.enqueue(session, kind="develop", task_id=task.id, dedupe_key=f"develop:{task.id}:retry:{task.version}",
                      payload=payload)
    audit(session, action="task.retry", target_type="task", target_id=task.id, after={"kind": kind})
    return task


MAX_CONDITIONS = 10
# Kinds whose plain retry would not run an agent again (they redo only the delivery or a CI run): continuing
# with conditions means a new development round instead (ADR-179).
_REDO_ONLY = ("delivery_failed", "local_ci_error")


def add_condition(task: Task, text: str) -> None:
    """Keep the owner's condition on the task: every later developer, reviewer and arbiter prompt gets it."""
    conds = [*(task.metadata_json.get("owner_conditions") or []),
             {"text": text, "at": datetime.now(UTC).isoformat(timespec="seconds"),
              "by": current_actor.get() or "admin"}]
    task.metadata_json = {**task.metadata_json, "owner_conditions": conds[-MAX_CONDITIONS:]}


def continue_with_conditions(session: Session, task_id: int, text: str) -> Task:
    """ADR-179 "加条件继续做": the owner adds conditions (what counts as done, what may be skipped, a hint) to a
    task that stopped, and it goes on. Blocked / failed: another round on the same task, keeping its work; the
    developer gets the text as a finding and every later prompt (developer, reviewer, arbiter) as the owner's
    conditions. Cancelled / completed: a copy of the task with the conditions, started at once.
    Returns the task that goes on."""
    text = text.strip()
    if not text:
        raise DomainError("请写下要加的条件", code="invalid")
    task = get_task(session, task_id, lock=True)
    feedback = [{"severity": "major", "file": "", "line": None,
                 "summary": f"The owner added conditions for continuing this task (they take priority over "
                            f"earlier review findings where they conflict): {text}",
                 "suggestion": text}]
    if task.state in TERMINAL:
        new = clone_task(session, task.id)
        new.description = (new.description + "\n\n" if new.description else "") + f"补充条件（来自 #{task.id}）：{text}"
        add_condition(new, text)
        append_event(session, task, "task.continued", {"text": text, "to_task_id": new.id}, actor_role="human")
        audit(session, action="task.continue", target_type="task", target_id=task.id,
              after={"to_task_id": new.id, "text": text})
        session.flush()
        return start_task(session, new.id)
    if task.state not in ("failed", "blocked"):
        raise Conflict(f"任务正在进行（{task.state}），停下后才能加条件继续", code="illegal_transition")
    add_condition(task, text)
    append_event(session, task, "task.continued", {"text": text}, actor_role="human")
    kind = task.metadata_json.get("last_failure_kind", "")
    if kind in _REDO_ONLY or not kind:
        task.metadata_json = {**task.metadata_json, "last_failure_kind": "max_cycles"}
    if task.metadata_json.get("auto_retries"):   # a person continuing starts a fresh allowance (ADR-072)
        task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "auto_retries"}
    session.flush()
    audit(session, action="task.continue", target_type="task", target_id=task.id, after={"text": text})
    return retry_task(session, task.id, feedback=feedback)


# --------------------------------------------------------------------------- approvals


def _get_approval(session: Session, approval_id: int) -> Approval:
    appr = session.get(Approval, approval_id, with_for_update=True)
    if appr is None:
        raise NotFound("approval not found", code="not_found")
    return appr


def approve(session: Session, approval_id: int, *, target_hash: str | None, reason: str = "") -> Approval:
    from app.workflows.pipeline import approval_target_hash, latest_dev_run

    appr = _get_approval(session, approval_id)
    if appr.status == "approved":
        return appr  # idempotent duplicate POST
    if appr.status != "pending":
        raise Conflict(f"approval is {appr.status}", code=f"approval_{appr.status}")
    if target_hash is not None and target_hash != appr.target_hash:
        raise Conflict("approval target changed; reload and review again", code="target_mismatch")
    task = get_task(session, appr.task_id, lock=True)
    if appr.category == "plan":
        p_dev, p_rev = ensure_assignments(session, task)
        current = _plan_hash(task.id, plan_snapshot(session, task, p_dev, p_rev)) if p_dev and p_rev else ""
        if task.state not in ("draft", "ready") or current != appr.target_hash:
            appr.status = "superseded"
            appr.decided_at = datetime.now(UTC)
            append_event(session, task, "approval.superseded", {"approval_id": appr.id, "reason": "plan changed"})
            session.commit()
            raise Conflict("the task or its assignment changed after this plan was shown", code="approval_superseded")
    if appr.category == "breakdown" and (task.state != "awaiting_approval"
                                         or appr.snapshot.get("task_version") != task.version):
        appr.status = "superseded"
        appr.decided_at = datetime.now(UTC)
        append_event(session, task, "approval.superseded", {"approval_id": appr.id, "reason": "goal changed"})
        session.commit()
        raise Conflict("the goal changed after this breakdown was proposed", code="approval_superseded")
    if appr.category == "final":
        if task.state != "awaiting_approval":
            raise Conflict(f"task is {task.state}, not awaiting approval", code="illegal_transition")
        dev = latest_dev_run(session, task.id)
        current = ""
        if dev is not None:
            diff_text = gitrepo.diff(task.project_id, task.metadata_json.get("base_sha", ""), dev.commit_sha)
            current = approval_target_hash(task.id, dev.commit_sha, diff_text)
        if current != appr.target_hash:
            appr.status = "superseded"
            appr.decided_at = datetime.now(UTC)
            append_event(session, task, "approval.superseded", {"approval_id": appr.id, "reason": "diff changed"})
            # Persist the supersede even though the request fails.
            session.commit()
            raise Conflict("the change was modified after this approval was requested", code="approval_superseded")
    appr.status = "approved"
    appr.decided_by = current_actor.get()
    appr.decided_at = datetime.now(UTC)
    appr.decision_reason = reason
    append_event(session, task, "approval.decided",
                 {"approval_id": appr.id, "category": appr.category, "decision": "approved", "reason": reason})
    _after_approved(session, appr, task)
    audit(session, action="approval.approve", target_type="approval", target_id=appr.id,
          after={"status": appr.status, "reason": reason})
    return appr


def _mark_auto_approved(session: Session, appr: Approval, task: Task, verdict: approval_policy.Verdict) -> None:
    reason = "自动通过（小版本）：" + "；".join(verdict.reasons)
    appr.status = "approved"
    appr.decided_by = approval_policy.AUTO_ACTOR
    appr.decided_at = datetime.now(UTC)
    appr.decision_reason = reason
    append_event(session, task, "approval.auto_approved",
                 {"approval_id": appr.id, "category": appr.category, "reasons": verdict.reasons})
    audit(session, action="approval.auto_approve", target_type="approval", target_id=appr.id,
          actor_id=approval_policy.AUTO_ACTOR, after={"status": appr.status, "reason": reason})


def judge_and_maybe_approve(session: Session, appr: Approval, task: Task, *, diff_text: str = "",
                            tests_passed: bool = True) -> bool:
    """ADR-130: record on a fresh pending approval whether it is a major version. A small one is approved
    at once by the platform and its work goes on (delivery, subtasks); a major one stays in the inbox.
    Returns True when it was approved here. Never raises for the caller's sake: on any error the
    approval simply stays pending for a human."""
    verdict = approval_policy.judge(session, appr.category, task, diff_text=diff_text, tests_passed=tests_passed)
    appr.snapshot = {**(appr.snapshot or {}), "policy": verdict.as_dict()}
    if appr.status != "pending":
        return False
    if verdict.major:
        _delegate(session, appr, task)
        return False
    try:
        with session.begin_nested():
            _mark_auto_approved(session, appr, task, verdict)
            session.flush()
            _after_approved(session, appr, task)
    except DomainError as e:
        appr.status = "pending"   # rolled back with the savepoint; make sure it waits for a human
        append_event(session, task, "approval.auto_approve_failed",
                     {"approval_id": appr.id, "category": appr.category, "error": str(e)})
        return False
    return True


def _delegate(session: Session, appr: Approval, task: Task) -> None:
    from app.workflows.delegate import maybe_delegate  # ADR-131

    maybe_delegate(session, appr, task)


def _after_approved(session: Session, appr: Approval, task: Task) -> None:
    """What an approval sets in motion, whether a human or the platform (ADR-130) approved it."""
    if appr.category == "final":
        # ADR-197: the reason no longer says it waits for a human final approval.
        task.state_reason = approved_reason(appr.decided_by == approval_policy.AUTO_ACTOR)
        queue.enqueue(session, kind="deliver", task_id=task.id, dedupe_key=f"deliver:{appr.id}",
                      payload={"approval_id": appr.id})
    elif appr.category == "plan":
        session.flush()
        start_task(session, task.id)
    elif appr.category == "breakdown":
        session.flush()
        ids = _create_subtasks(session, task, appr.snapshot)
        meta = dict(task.metadata_json)
        meta["subtask_ids"] = ids
        task.metadata_json = meta
        transition(session, task, "completed", reason=f"broken down into {len(ids)} tasks", actor="admin")
        append_event(session, task, "goal.decomposed", {"approval_id": appr.id, "subtask_ids": ids})
        if auto_starts(task) or approval_policy.hands_off(session):
            # ADR-130: with "only major versions need approval" the subtasks also start by themselves,
            # each one as soon as the tasks it depends on are merged.
            _start_all(session, ids, after=task.id)
    elif appr.category == "escalation":
        # The human grants more develop/review cycles (ADR-132: `escalation_extra_cycles`, default 3).
        task.max_review_cycles = task.review_cycle + int(runtime_settings.get(session, "escalation_extra_cycles"))
        meta = dict(task.metadata_json)
        meta["last_failure_kind"] = "max_cycles"
        task.metadata_json = meta
        session.flush()
        retry_task(session, task.id)


def reject(session: Session, approval_id: int, *, reason: str, rework: bool) -> Approval:
    appr = _get_approval(session, approval_id)
    if appr.status == "rejected":
        return appr
    if appr.status != "pending":
        raise Conflict(f"approval is {appr.status}", code=f"approval_{appr.status}")
    task = get_task(session, appr.task_id, lock=True)
    appr.status = "rejected"
    appr.decided_by = current_actor.get()
    appr.decided_at = datetime.now(UTC)
    appr.decision_reason = reason
    append_event(session, task, "approval.decided",
                 {"approval_id": appr.id, "category": appr.category, "decision": "rejected",
                  "reason": reason, "rework": rework})
    if appr.category == "tool":
        # Denying one tool call goes back to the agent (spec §10.1(2)); the run and task continue.
        pass
    elif appr.category == "plan":
        # "Modify or reject" the plan: the task goes back to draft to be edited and started again.
        if task.state == "ready":
            transition(session, task, "draft", reason=f"plan rejected: {reason}", actor="admin")
    elif rework and appr.category == "breakdown":
        # "Modify": plan again with the human's feedback (all feedback so far is kept).
        feedback = [*task.metadata_json.get("plan_feedback", []), reason or "Please propose a different breakdown"]
        meta = dict(task.metadata_json)
        meta["plan_feedback"] = feedback
        task.metadata_json = meta
        transition(session, task, "rework", reason=f"breakdown rejected: {reason}", actor="admin")
        _start_planning(session, task, f"replan{appr.id}", feedback)
    elif rework and appr.category == "final":
        next_cycle = task.review_cycle + 1
        task.max_review_cycles = max(task.max_review_cycles, next_cycle)
        transition(session, task, "rework", reason=f"human requested rework: {reason}", actor="admin")
        queue.enqueue(
            session, kind="develop", task_id=task.id, dedupe_key=f"develop:{task.id}:human:{appr.id}",
            payload={"cycle": next_cycle, "human_feedback": [
                {"severity": "major", "file": "", "line": None, "summary": reason or "Human requested changes",
                 "suggestion": reason}]},
        )
    elif rework:
        raise DomainError("rework is only valid for final approvals", code="invalid")
    else:
        cancel_task(session, task.id, reason=f"approval rejected: {reason}")
    audit(session, action="approval.reject", target_type="approval", target_id=appr.id,
          after={"status": appr.status, "reason": reason, "rework": rework})
    return appr


# --------------------------------------------------------------------------- stop everything (ADR-083)
HOLD_KEY = "platform_hold"   # internal row in app_settings, not an editable setting
PAUSABLE = ("queued", "rework", "running", "awaiting_tool_approval", "reviewing")


def on_hold(session: Session) -> bool:
    from app.models import AppSetting

    row = session.get(AppSetting, HOLD_KEY)
    return bool(row and row.value)


def pause_all(session: Session) -> list[int]:
    """Pause every task that is under way and hold automatic starts / resumes until resume_all."""
    ids = []
    for task in session.scalars(select(Task).where(Task.state.in_(PAUSABLE)).order_by(Task.id)):
        try:
            with session.begin_nested():
                pause_task(session, task.id)
                task.metadata_json = {**task.metadata_json, "paused_by_all": True}
            ids.append(task.id)
        except DomainError:
            continue
    runtime_settings.locked_row(session, HOLD_KEY, True, current_actor.get() or "admin").value = True
    audit(session, action="platform.pause_all", target_type="platform", target_id=0, after={"paused": ids})
    return ids


def resume_all(session: Session) -> list[int]:
    """Lift the hold and resume the tasks that pause_all paused (tasks paused one by one stay paused)."""
    from app.models import AppSetting

    row = session.get(AppSetting, HOLD_KEY)
    if row is not None:
        session.delete(row)
    ids = []
    for task in session.scalars(select(Task).where(Task.state == "paused").order_by(Task.priority, Task.id)):
        if not task.metadata_json.get("paused_by_all"):
            continue
        try:
            with session.begin_nested():
                task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "paused_by_all"}
                resume_task(session, task.id)
            ids.append(task.id)
        except DomainError:
            continue
    # Auto-start tasks whose dependencies completed while everything was on hold would otherwise wait forever.
    for task in session.scalars(select(Task).where(Task.state == "ready").order_by(Task.priority, Task.id)):
        if not auto_starts(task) or not dag.dependency_ids(session, task.id) or dag.unmet_dependencies(session, task):
            continue
        try:
            with session.begin_nested():
                start_task(session, task.id)
                last = max(dag.dependency_ids(session, task.id))
                append_event(session, task, "task.auto_started", {"after_task_id": last, "after": "resume_all"})
            ids.append(task.id)
        except DomainError:
            continue
    audit(session, action="platform.resume_all", target_type="platform", target_id=0, after={"resumed": ids})
    return ids



def start_scheduled(session: Session, now: datetime | None = None) -> list[int]:
    """Start every ready task whose scheduled time ("start_at", ADR-087) has come. Called by the workers
    about once a minute; one of them at a time does the work. Nothing starts while everything is on hold;
    a task that still waits for other tasks starts when they complete (it becomes an auto-start task)."""
    from sqlalchemy import text

    now = now or datetime.now(UTC)
    if on_hold(session) or not session.scalar(text("SELECT pg_try_advisory_xact_lock(7, 4)")):
        return []
    started: list[int] = []
    for task in session.scalars(scheduled_ready().order_by(Task.priority, Task.id).limit(500)):
        at = scheduled_at(task)
        if at is None or at > now:
            continue
        meta = {k: v for k, v in task.metadata_json.items() if k != "start_at"}
        unmet = dag.unmet_dependencies(session, task)
        if unmet:
            task.metadata_json = {**meta, "auto_start": True}
            continue
        try:
            with session.begin_nested():
                task.metadata_json = meta
                start_task(session, task.id)
                append_event(session, task, "task.scheduled_started", {"start_at": at.isoformat()})
            started.append(task.id)
        except DomainError as e:
            task.metadata_json = meta   # one try: the failure is shown, a person starts it by hand
            append_event(session, task, "task.auto_start_failed", {"error": str(e), "start_at": at.isoformat()})
    return started


def scheduled_ready() -> Any:
    """Ready tasks that carry a start time; the JSONB key test keeps the minute check cheap with many tasks."""
    return select(Task).where(Task.state == "ready", Task.metadata_json.has_key("start_at"))


def scheduled_at(task: Task) -> datetime | None:
    raw = task.metadata_json.get("start_at")
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def retry_failed(session: Session, project_id: int | None = None) -> dict[str, list[dict[str, Any]] | list[int]]:
    """Retry every failed task at once (ADR-088), e.g. after a night where an agent was down. Each task is retried
    on its own: one that cannot be retried (no reviewer, nothing to review) is reported and the rest go on."""
    q = select(Task).where(Task.state == "failed").order_by(Task.priority, Task.id)
    if project_id is not None:
        q = q.where(Task.project_id == project_id)
    retried: list[int] = []
    skipped: list[dict[str, Any]] = []
    for task in session.scalars(q.limit(200)):
        try:
            with session.begin_nested():
                # A person asked: a fresh automatic-retry allowance, as with the single retry (ADR-072).
                task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "auto_retries"}
                retry_task(session, task.id)
            retried.append(task.id)
        except DomainError as e:
            skipped.append({"task_id": task.id, "error": str(e)})
    audit(session, action="task.retry_failed", target_type="platform", target_id=0,
          after={"retried": retried, "skipped": [s["task_id"] for s in skipped]})
    return {"retried": retried, "skipped": skipped}


# What a copy keeps (ADR-104): how the task is meant to be done, not what happened to it.
CLONE_KEEPS = ("source", "kind", "challenge", "require_plan_approval", "token_budget", "cost_budget_usd",
               "mock_scenario")


def clone_task(session: Session, task_id: int) -> Task:
    """A new ready task with the same order (title, description, criteria, priority, settings), for a task
    that was cancelled, failed for good, or should simply run again. Agents are chosen afresh at start."""
    src = get_task(session, task_id)
    meta = {k: src.metadata_json[k] for k in CLONE_KEEPS if k in src.metadata_json}
    task = create_task(session, {
        "project_id": src.project_id, "title": src.title, "description": src.description,
        "priority": src.priority, "acceptance_criteria": list(src.acceptance_criteria or []),
        "max_review_cycles": src.max_review_cycles, "metadata_json": {**meta, "cloned_from": src.id},
    })
    append_event(session, src, "task.cloned", {"to_task_id": task.id})
    return task


def set_priority(session: Session, task_id: int, priority: int) -> Task:
    """Change only the priority, in any state before the end (ADR-122): the queue picks jobs by their task's
    priority (ADR-084), so raising a queued task makes it run next without editing anything else."""
    task = get_task(session, task_id, lock=True)
    if task.state in TERMINAL:
        raise Conflict(f"task is {task.state}", code="illegal_transition")
    before = task.priority
    if before != priority:
        task.priority = priority
        append_event(session, task, "task.priority_changed", {"from": before, "to": priority})
        audit(session, action="task.priority", target_type="task", target_id=task.id,
              before={"priority": before}, after={"priority": priority})
    return task
