"""Result evaluation and the experience library (ADR-140)."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth.token import current_actor
from app.models import Incident, Lesson, Project, Task, TaskRetro
from app.services import distill, learning
from app.services.audit import audit
from app.services.errors import NotFound

router = APIRouter(tags=["learning"])


class LessonIn(BaseModel):
    text: str = Field(min_length=4, max_length=600)
    project_id: int | None = None


class LessonPatch(BaseModel):
    text: str | None = Field(default=None, min_length=4, max_length=600)
    status: str | None = Field(default=None, pattern="^(active|off)$")


def _actor(_: Request) -> str:
    return current_actor.get() or "admin"


@router.get("/learning/overview")
def overview(days: int = 30, project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """How well tasks reach their goal, per agent / model / kind of task, and what the platform has learned."""
    if not 1 <= days <= 365:
        raise HTTPException(422, "days must be between 1 and 365")
    return learning.overview(db, days, project_id)


@router.get("/learning/lessons")
def list_lessons(project_id: int | None = None, status: str | None = None, db: Session = DB) -> list[dict[str, Any]]:
    q = select(Lesson)
    if project_id is not None:
        q = q.where(or_(Lesson.project_id == project_id, Lesson.project_id.is_(None)))
    if status:
        q = q.where(Lesson.status == status)
    else:
        q = q.where(Lesson.status != "merged")   # ADR-166: merged into another entry by the distiller
    rows = db.scalars(q.order_by(Lesson.status, Lesson.hits.desc(), Lesson.id.desc()).limit(500))
    return [learning.lesson_view(x) for x in rows]


@router.post("/learning/lessons", status_code=201)
def add_lesson(body: LessonIn, request: Request, db: Session = DB) -> dict[str, Any]:
    """A rule the owner writes by hand: given to every later task of the project (or of all projects)."""
    if body.project_id is not None and db.get(Project, body.project_id) is None:
        raise NotFound(f"project {body.project_id} not found")
    lesson = learning.add_lesson(db, project_id=body.project_id, text=body.text, origin="manual")
    lesson.origin = "manual"
    audit(db, action="lesson.add", target_type="lesson", target_id=str(lesson.id), actor_id=_actor(request),
          after={"text": lesson.text, "project_id": lesson.project_id})
    db.flush()
    return learning.lesson_view(lesson)


@router.patch("/learning/lessons/{lesson_id}")
def patch_lesson(lesson_id: int, body: LessonPatch, request: Request, db: Session = DB) -> dict[str, Any]:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise NotFound(f"lesson {lesson_id} not found")
    before = {"text": lesson.text, "status": lesson.status}
    if body.text is not None:
        lesson.text = " ".join(body.text.split())
        lesson.updated_at = func.now()   # ADR-166: the documents are rewritten
    if body.status is not None:
        lesson.status = body.status
        lesson.updated_at = func.now()
    audit(db, action="lesson.update", target_type="lesson", target_id=str(lesson.id), actor_id=_actor(request),
          before=before, after={"text": lesson.text, "status": lesson.status})
    db.flush()
    return learning.lesson_view(lesson)


@router.delete("/learning/lessons/{lesson_id}", status_code=204)
def delete_lesson(lesson_id: int, request: Request, db: Session = DB) -> None:
    lesson = db.get(Lesson, lesson_id)
    if lesson is None:
        raise NotFound(f"lesson {lesson_id} not found")
    audit(db, action="lesson.delete", target_type="lesson", target_id=str(lesson.id), actor_id=_actor(request),
          before={"text": lesson.text})
    # ADR-166: the mistakes it was distilled from go with it (otherwise the next minute would distil it again)
    db.execute(sa_delete(Incident).where(Incident.lesson_id == lesson.id))
    db.delete(lesson)


@router.get("/learning/docs")
def lesson_docs(project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """ADR-166: the distilled lesson documents (Markdown), the distiller's state and the latest mistakes."""
    if project_id is not None and db.get(Project, project_id) is None:
        raise NotFound(f"project {project_id} not found")
    return distill.view(db, project_id)


@router.post("/learning/distill")
def distill_now(request: Request, project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """Distil now: new mistakes into lessons and documents at once; the agent's merge on the worker's next minute."""
    distill.request(db)
    audit(db, action="lesson.distill", target_type="lesson", target_id="all", actor_id=_actor(request), after={})
    db.flush()
    return distill.view(db, project_id)


@router.get("/tasks/{task_id}/retro")
def task_retro(task_id: int, db: Session = DB) -> dict[str, Any] | None:
    """The task's retrospective (null while it has not ended)."""
    if db.get(Task, task_id) is None:
        raise NotFound(f"task {task_id} not found")
    r = db.scalar(select(TaskRetro).where(TaskRetro.task_id == task_id))
    if r is None:
        return None
    lessons = {x.id: x for x in db.scalars(select(Lesson).where(Lesson.id.in_(r.lesson_ids or [-1])))}
    return learning.retro_view(r, lessons)
