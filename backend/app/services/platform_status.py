"""What the platform looks like right now, in words, for the agents that answer the owner (ADR-139).

Without it an answering agent only sees the project's code and cannot say how many agents are online or why
task #11 failed. Built from the database at the moment the reply starts; it is data, never instructions."""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, AgentRun, Approval, Job, Project, Review, ReviewFinding, Task, TaskRetro
from app.services import waiting
from app.services.assignment import active_run_count, current_agents, in_work_hours

MAX_REFERENCED = 5
RECENT_TASKS = 15
_REF = re.compile(r"(?:#|＃|第\s*|任务\s*|task\s*)(\d{1,7})(?:\s*个任务|\s*号)?", re.IGNORECASE)


def referenced_task_ids(text: str) -> list[int]:
    """Task numbers the owner mentions: "#11", "第 11 个任务", "任务 11", "task 11"."""
    seen: list[int] = []
    for m in _REF.finditer(text or ""):
        n = int(m.group(1))
        if n not in seen:
            seen.append(n)
    return seen[:MAX_REFERENCED]


def _cut(s: str | None, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def agents_block(db: Session) -> list[str]:
    limited = waiting.limited_until(db)
    rows = list(db.scalars(select(AgentInstance).order_by(AgentInstance.id)))
    usable = [a for a in rows if a.enabled and a.health != "unhealthy"]
    lines = [f"Agents: {len(rows)} configured, {sum(a.enabled for a in rows)} enabled, "
             f"{len(usable)} enabled and not unhealthy (usable now)."]
    for a in rows:
        bits = ["enabled" if a.enabled else "disabled", f"health {a.health}", f"adapter {a.adapter}",
                f"running {active_run_count(db, a.id)}/{a.max_concurrency}"]
        if limited.get(a.id):
            bits.append(f"usage limit until {limited[a.id]}")
        if a.enabled and not in_work_hours(a):
            bits.append("outside its working hours")
        if a.health_detail and a.health != "healthy":
            bits.append(f"detail: {_cut(a.health_detail, 160)}")
        lines.append(f"  - {a.id} ({a.display_name}, {a.provider_id}): " + ", ".join(bits))
    return lines


def task_detail(db: Session, task: Task) -> list[str]:
    who = current_agents(db, task.id)
    lines = [f"Task #{task.id} \"{task.title}\" (project {task.project_id}): state {task.state}, "
             f"review cycle {task.review_cycle}/{task.max_review_cycles}, "
             f"developer {who.get('developer') or '-'}, reviewer {who.get('reviewer') or '-'}."]
    if task.state_reason:
        lines.append(f"  state reason: {_cut(task.state_reason, 500)}")
    meta = task.metadata_json or {}
    if meta.get("auto_retries"):
        lines.append(f"  automatic retries used: {meta['auto_retries']}")
    if meta.get("last_failure_kind"):
        lines.append(f"  last failure kind: {meta['last_failure_kind']}")
    for r in db.scalars(select(AgentRun).where(AgentRun.task_id == task.id).order_by(AgentRun.id.desc()).limit(6)):
        err = f", error: {_cut(r.error, 300)}" if r.error else ""
        tests = "" if r.tests_passed is None else f", tests {'passed' if r.tests_passed else 'failed'}"
        lines.append(f"  run {r.id}: {r.role} by {r.agent_instance_id}, cycle {r.cycle}, {r.status}{tests}{err}")
    for j in db.scalars(select(Job).where(Job.task_id == task.id, Job.last_error != "")
                        .order_by(Job.id.desc()).limit(3)):
        lines.append(f"  job {j.id} ({j.kind}) {j.status}, attempts {j.attempts}: {_cut(j.last_error, 300)}")
    rev = db.scalar(select(Review).where(Review.task_id == task.id).order_by(Review.id.desc()).limit(1))
    if rev is not None:
        lines.append(f"  last review (cycle {rev.cycle}): {rev.verdict} — {_cut(rev.summary, 300)}")
        for f in db.scalars(select(ReviewFinding).where(ReviewFinding.review_id == rev.id).limit(5)):
            lines.append(f"    [{f.severity}] {f.file or '-'}: {_cut(f.summary, 200)}")
    lines += _task_more(db, task)
    return lines


def _task_more(db: Session, task: Task) -> list[str]:
    """ADR-205: times, delivery, what it waits on, the stop card, its machine run and its retrospective."""
    from app.services import explain, platform_facts, task_machines, waiting_on
    from app.services.platform_facts import when

    meta = task.metadata_json or {}
    lines = [f"  created {when(task.created_at)}, last change {when(task.updated_at)}"
             + (f", conversation #{meta['conversation_id']}" if meta.get("conversation_id") else "")]
    if meta.get("pull_request_url") or meta.get("pushed_branch"):
        lines.append(f"  delivered: branch {meta.get('pushed_branch') or '-'}, "
                     f"PR {meta.get('pull_request_url') or '-'}")
    wait = waiting_on.for_tasks(db, [task]).get(task.id)
    if wait:
        lines.append(f"  waiting on: {wait} (approval = the owner must decide; local_ci = the local CI agent; "
                     "merge = the platform merges; confirm = the owner looks at a sketch before the work starts)")
    card = explain.explain(db, task) or {}
    if card.get("headline") or card.get("cause"):
        lines.append(f"  stop card (shown to the owner): {_cut(card.get('headline'), 120)}; 原因 "
                     f"{_cut(card.get('cause'), 300)}; 怎么修改 {_cut(card.get('fix'), 300)}")
    for c in (meta.get("owner_conditions") or [])[-3:]:
        if isinstance(c, dict):
            lines.append(f"  owner's added condition: {_cut(c.get('text'), 200)}")
    stage = task_machines.stage_out(task)
    if stage is not None or meta.get("machines"):
        lines += ["  " + x for x in platform_facts.machine_runs_lines(db, task)]
    retro = db.scalar(select(TaskRetro).where(TaskRetro.task_id == task.id))
    if retro is not None:
        lines.append(f"  retrospective: {retro.outcome}, score {retro.score}, rounds {retro.rounds}, "
                     f"tokens {int(retro.tokens):,}, cost ${float(retro.cost_usd):.2f}"
                     + (f", shortfalls: {_cut('; '.join(retro.shortfalls), 200)}" if retro.shortfalls else ""))
    return lines


def snapshot(db: Session, project_id: int | None, owner_text: str = "", topics: list[str] | None = None) -> str:
    """The platform's state as plain text: agents, task counts, recent tasks, the tasks the owner named, and
    (ADR-205) an overview of everything else plus the detail of the subjects the owner's words touch.
    `topics`, when given, receives the subjects given in detail."""
    lines = ["Live platform status (read from the platform database just now):"]
    lines += agents_block(db)
    states: dict[str, int] = {st: n for st, n in db.execute(select(Task.state, func.count()).group_by(Task.state))}
    lines.append("All tasks by state: " + (", ".join(f"{k} {v}" for k, v in sorted(states.items())) or "none"))
    pending = db.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending")) or 0
    lines.append(f"Approvals waiting: {pending}. Platform agent runs running now: "
                 f"{db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.status == 'running')) or 0}.")
    q = select(Task).order_by(Task.id.desc()).limit(RECENT_TASKS)
    if project_id:
        project = db.get(Project, project_id)
        q = q.where(Task.project_id == project_id)
        lines.append(f"Most recent tasks in project \"{project.name if project else project_id}\":")
    else:
        lines.append("Most recent tasks:")
    for t in db.scalars(q):
        stuck = t.state in ("failed", "blocked", "paused")
        reason = f" — {_cut(t.state_reason, 140)}" if t.state_reason and stuck else ""
        lines.append(f"  - #{t.id} [{t.state}] {_cut(t.title, 80)}{reason}")
    for n in referenced_task_ids(owner_text):
        task = db.get(Task, n)
        if task is None:
            lines.append(f"Task #{n} that the owner mentions does not exist.")
        else:
            lines += task_detail(db, task)
    from app.services import platform_facts

    more, given = platform_facts.build(db, project_id, owner_text)
    if topics is not None:
        topics[:] = given
    return "\n".join(lines) + more
