import io
import zipfile
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth.token import current_actor
from app.config import get_settings
from app.models import AgentAssignment, Task, TaskDependency
from app.schemas import (
    AssignIn,
    DeliverableFile,
    DeliverablesOut,
    RaiseBudgetIn,
    RaiseBudgetOut,
    TaskBatchIn,
    TaskContinueIn,
    TaskExplainOut,
    TaskIn,
    TaskNoteIn,
    TaskOut,
    TaskPatch,
    TaskPriorityIn,
    TaskUsageOut,
)
from app.services import dag, limits, waiting_on
from app.services import tasks as svc
from app.services.assignment import current_agents
from app.services.errors import Invalid, NotFound
from app.services.events import append_event, event_to_dict

router = APIRouter(prefix="/tasks", tags=["tasks"])


def to_out(db: Session, task: Task) -> TaskOut:
    db.flush()
    db.refresh(task)
    out = TaskOut.model_validate(task)
    agents = current_agents(db, task.id)
    out.developer_agent_id = agents.get("developer")
    out.reviewer_agent_id = agents.get("reviewer")
    out.planner_agent_id = agents.get("planner")
    out.challenger_agent_id = agents.get("challenger")
    out.depends_on = dag.dependency_ids(db, task.id)
    out.waiting_on = waiting_on.for_tasks(db, [task]).get(task.id)
    return out


def to_outs(db: Session, tasks: list[Task]) -> list[TaskOut]:
    """Same as [to_out(db, t) for t in tasks], with a few queries in total instead of several per task (ADR-055)."""
    ids = [t.id for t in tasks]
    agents: dict[int, dict[str, str | None]] = {}
    deps: dict[int, list[int]] = {}
    if ids:
        for tid, role, agent_id in db.execute(
            select(AgentAssignment.task_id, AgentAssignment.role, AgentAssignment.agent_instance_id).where(
                AgentAssignment.task_id.in_(ids), AgentAssignment.active
            )
        ):
            agents.setdefault(tid, {})[role] = agent_id
        for tid, dep in db.execute(
            select(TaskDependency.task_id, TaskDependency.depends_on_task_id).where(TaskDependency.task_id.in_(ids))
        ):
            deps.setdefault(tid, []).append(dep)
    waits = waiting_on.for_tasks(db, tasks)
    outs = []
    for t in tasks:
        out = TaskOut.model_validate(t)
        a = agents.get(t.id, {})
        out.developer_agent_id, out.reviewer_agent_id, out.planner_agent_id = (
            a.get("developer"), a.get("reviewer"), a.get("planner"))
        out.challenger_agent_id = a.get("challenger")
        out.depends_on = deps.get(t.id, [])
        out.waiting_on = waits.get(t.id)
        outs.append(out)
    return outs


@router.post("", response_model=TaskOut, status_code=201)
def create_task(body: TaskIn, db: Session = DB) -> TaskOut:
    return to_out(db, svc.create_task(db, body.model_dump()))


@router.post("/batch", response_model=list[TaskOut], status_code=201)
def create_tasks(body: TaskBatchIn, db: Session = DB) -> list[TaskOut]:
    """The command bar's "one task per line" (ADR-070). One transaction: if any task is invalid or cannot
    start, nothing is created, so a half-sent order never leaves orphan tasks. Tasks are started in order
    in the same session, so the scheduler sees the earlier ones as load and spreads the batch over agents."""
    tasks: list[Task] = []
    at = body.start_at and (body.start_at if body.start_at.tzinfo else body.start_at.replace(tzinfo=UTC))
    later = at if body.start and at and at > datetime.now(UTC) else None
    for spec in body.tasks:
        data = spec.model_dump()
        if body.chain and tasks:
            data["depends_on"] = [*data["depends_on"], tasks[-1].id]
            data["metadata_json"] = {**data["metadata_json"], "auto_start": True}
        if later and not (body.chain and tasks):
            # Only the first of a chain carries the time; the rest follow it as usual.
            data["metadata_json"] = {**data["metadata_json"], "start_at": later.isoformat()}
        tasks.append(svc.create_task(db, data))
    if body.start and not later:
        tasks = [svc.start_task(db, t.id) for t in tasks]
    return [to_out(db, t) for t in tasks]


@router.post("/pause-all")
def pause_all(db: Session = DB) -> dict[str, list[int]]:
    """Stop everything (ADR-083): pause all tasks under way and hold automatic starts and resumes."""
    return {"paused": svc.pause_all(db)}


@router.post("/retry-failed")
def retry_failed(project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """Retry every failed task (ADR-088); the ones that cannot be retried are listed with the reason."""
    return svc.retry_failed(db, project_id)


@router.post("/resume-all")
def resume_all(db: Session = DB) -> dict[str, list[int]]:
    """Lift the stop and resume the tasks it paused (ADR-083)."""
    return {"resumed": svc.resume_all(db)}


@router.get("", response_model=list[TaskOut])
def list_tasks(
    project_id: int | None = None, state: str | None = None, db: Session = DB,
    limit: int = Query(default=500, ge=0, le=2000),
) -> list[TaskOut]:
    # The newest `limit` tasks (an old install must still show today's work), shown by priority.
    q = select(Task).order_by(Task.id.desc()).limit(limit)
    if project_id is not None:
        q = q.where(Task.project_id == project_id)
    if state:
        q = q.where(Task.state.in_(state.split(",")))
    tasks = sorted(db.scalars(q), key=lambda t: (t.priority, t.id))
    return to_outs(db, tasks)


@router.get("/{task_id}", response_model=TaskOut)
def get_task(task_id: int, db: Session = DB) -> TaskOut:
    return to_out(db, svc.get_task(db, task_id))


@router.get("/{task_id}/explain", response_model=TaskExplainOut | None)
def explain(task_id: int, db: Session = DB) -> dict[str, Any] | None:
    """Why the task stopped and what to do next, in Chinese (ADR-179); null while it runs or after a clean finish."""
    from app.services.explain import explain as build

    return build(db, svc.get_task(db, task_id))


@router.post("/{task_id}/continue", response_model=TaskOut)
def continue_task(task_id: int, body: TaskContinueIn, db: Session = DB) -> TaskOut:
    """"加条件继续做" (ADR-179): add the owner's conditions and go on. A stopped task continues itself; a cancelled
    or completed one is copied with the conditions and started (the returned task is then the new one)."""
    return to_out(db, svc.continue_with_conditions(db, task_id, body.text))


@router.post("/{task_id}/raise-budget", response_model=RaiseBudgetOut)
def raise_budget(task_id: int, body: RaiseBudgetIn, db: Session = DB) -> dict[str, Any]:
    """「加预算重试」 (ADR-196): raise the incubated project's token budget that stopped this task, then retry it."""
    from app.services import budget_retry

    return budget_retry.raise_and_retry(db, task_id, body.token_budget, actor=current_actor.get() or "admin")


@router.get("/{task_id}/usage", response_model=TaskUsageOut)
def task_usage(task_id: int, db: Session = DB) -> TaskUsageOut:
    """Spec §7.2 cumulative budget: what this task's real-agent runs used, and its budget."""
    return TaskUsageOut(**limits.task_usage_view(db, svc.get_task(db, task_id)))


@router.patch("/{task_id}", response_model=TaskOut)
def patch_task(task_id: int, body: TaskPatch, db: Session = DB) -> TaskOut:
    changes = body.model_dump(exclude_unset=True)
    expected = changes.pop("expected_version")
    return to_out(db, svc.update_task(db, task_id, expected, changes))


@router.post("/{task_id}/assign", response_model=TaskOut)
def assign(task_id: int, body: AssignIn, db: Session = DB) -> TaskOut:
    return to_out(db, svc.assign(db, task_id, body.developer_agent_id, body.reviewer_agent_id))


@router.post("/{task_id}/start", response_model=TaskOut)
def start(task_id: int, db: Session = DB) -> TaskOut:
    return to_out(db, svc.start_task(db, task_id))


@router.post("/{task_id}/pause", response_model=TaskOut)
def pause(task_id: int, db: Session = DB) -> TaskOut:
    return to_out(db, svc.pause_task(db, task_id))


@router.post("/{task_id}/resume", response_model=TaskOut)
def resume(task_id: int, db: Session = DB) -> TaskOut:
    return to_out(db, svc.resume_task(db, task_id))


@router.post("/{task_id}/cancel", response_model=TaskOut)
def cancel(task_id: int, db: Session = DB) -> TaskOut:
    return to_out(db, svc.cancel_task(db, task_id))


@router.delete("/{task_id}")
def delete(task_id: int, db: Session = DB) -> dict[str, Any]:
    """Remove a finished, failed or not-yet-started task (ADR-129). Active tasks must be cancelled first."""
    return svc.delete_task(db, task_id)


@router.get("/{task_id}/chain")
def chain(task_id: int, db: Session = DB) -> dict[str, list[dict[str, Any]]]:
    """What this task waits for and what waits for it, with their states (ADR-113)."""
    svc.get_task(db, task_id)

    def rows(q: Any) -> list[dict[str, Any]]:
        return [{"id": t.id, "title": t.title, "state": t.state, "auto_start": bool(t.metadata_json.get("auto_start"))}
                for t in db.scalars(q.order_by(Task.id))]

    return {
        "depends_on": rows(select(Task).join(TaskDependency, TaskDependency.depends_on_task_id == Task.id)
                           .where(TaskDependency.task_id == task_id)),
        "dependents": rows(select(Task).join(TaskDependency, TaskDependency.task_id == Task.id)
                           .where(TaskDependency.depends_on_task_id == task_id)),
    }


@router.post("/{task_id}/clone", response_model=TaskOut, status_code=201)
def clone(task_id: int, db: Session = DB) -> TaskOut:
    """Copy the order into a new ready task (ADR-104); start it like any other."""
    return to_out(db, svc.clone_task(db, task_id))


@router.post("/{task_id}/priority", response_model=TaskOut)
def priority(task_id: int, body: TaskPriorityIn, db: Session = DB) -> TaskOut:
    """Raise or lower a task while it waits or runs (ADR-122)."""
    return to_out(db, svc.set_priority(db, task_id, body.priority))


@router.post("/{task_id}/notes", status_code=201)
def add_note(task_id: int, body: TaskNoteIn, db: Session = DB) -> dict[str, Any]:
    """Leave a note on the task's timeline (ADR-096): who wrote it and when, kept with the task's history."""
    task = svc.get_task(db, task_id)
    ev = append_event(db, task, "task.note", {"text": body.text.strip(), "by": current_actor.get() or "admin"},
                      actor_role="human")
    assert ev is not None
    return event_to_dict(ev)


@router.post("/{task_id}/retry", response_model=TaskOut)
def retry(task_id: int, db: Session = DB) -> TaskOut:
    task = svc.get_task(db, task_id)
    if task.metadata_json.get("auto_retries"):   # a person retrying starts a fresh allowance (ADR-072)
        task.metadata_json = {k: v for k, v in task.metadata_json.items() if k != "auto_retries"}
    return to_out(db, svc.retry_task(db, task_id))


MAX_DELIVERABLE_FILES = 50
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024


def _deliverable_files(db: Session, task_id: int) -> tuple[Task, str, str | None, list[tuple[str, bytes, bool]]]:
    """A document task's files (ADR-036) at its latest development commit: (name, data, is_text).
    Text is redacted; binary files (images, PDFs) are passed through as they are (ADR-048)."""
    from app.services import gitrepo
    from app.services.redact import redact_text
    from app.services.testing import deliverable_dir
    from app.workflows.pipeline import latest_dev_run

    task = svc.get_task(db, task_id)
    run = latest_dev_run(db, task.id)
    rel = deliverable_dir(task.id)
    if run is None or not run.commit_sha:
        return task, rel, None, []
    repo = gitrepo.repo_path(task.project_id)
    names = gitrepo.git_paths(repo, "ls-tree", "-r", "-z", "--name-only", run.commit_sha, "--", rel + "/")
    secret = [get_settings().admin_token]
    files: list[tuple[str, bytes, bool]] = []
    for name in names[:MAX_DELIVERABLE_FILES]:
        data = gitrepo.git_bytes(repo, "show", f"{run.commit_sha}:{name}")
        try:
            files.append((name, redact_text(data.decode("utf-8"), secret).encode("utf-8"), True))
        except UnicodeDecodeError:
            files.append((name, data, False))
    return task, rel, run.commit_sha, files


@router.get("/{task_id}/deliverables", response_model=DeliverablesOut)
def deliverables(task_id: int, db: Session = DB) -> DeliverablesOut:
    """Files a document task produced (ADR-036), read from its latest reviewed-or-later commit."""
    from app.services.redact import truncate

    task, rel, sha, raw = _deliverable_files(db, task_id)
    limit = get_settings().max_artifact_bytes
    files = []
    for name, data, is_text in raw:
        if not is_text:
            files.append(DeliverableFile(path=name, content="", truncated=False, binary=True))
            continue
        text, cut = truncate(data.decode("utf-8"), limit)
        files.append(DeliverableFile(path=name, content=text, truncated=cut))
    return DeliverablesOut(task_id=task.id, path=rel, commit_sha=sha, files=files)


@router.get("/{task_id}/deliverables.zip", response_class=Response,
            responses={200: {"content": {"application/zip": {}}}})
def deliverables_zip(task_id: int, db: Session = DB) -> Response:
    """All of a document task's files in one zip, untruncated (ADR-044)."""
    task, rel, sha, raw = _deliverable_files(db, task_id)
    if not raw:
        raise NotFound("this task has no deliverables yet")
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data, _ in raw:
            total += len(data)
            if total > MAX_ARCHIVE_BYTES:
                raise Invalid("deliverables are too large to download in one archive")
            zf.writestr(name.removeprefix(rel + "/"), data)
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="task-{task.id}-{(sha or "")[:8]}.zip"'})
