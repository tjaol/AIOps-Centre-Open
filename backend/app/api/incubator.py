"""Incubator (ADR-148): the lifecycle of the projects the platform hatches itself."""

from typing import Any

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth.token import current_actor
from app.models import AppSetting
from app.schemas import (
    ArchiveIn,
    BriefIn,
    BriefOut,
    CostBoardOut,
    FoundOut,
    GraduationApproveIn,
    GraduationModuleIn,
    GraduationWantsIn,
    IdeaIn,
    IdeaOut,
    IdeasOut,
    IdeaStatusIn,
    IncubatedProject,
    IncubationEnrollIn,
    IncubationEvaluationIn,
    IncubationMoveIn,
    IncubationPatch,
    IncubatorOut,
    MonthlyOut,
    RehearsalOut,
    ReviveIn,
    RoundOut,
    TaskRef,
    UsageDocOut,
)
from app.services import graduation, ideas, incubator, portfolio, rehearsal, runtime_settings

router = APIRouter(prefix="/incubator", tags=["incubator"])


def _actor() -> str:
    return current_actor.get() or "admin"


@router.get("", response_model=IncubatorOut)
def get_incubator(db: Session = DB) -> dict[str, Any]:
    return incubator.overview(db)


@router.post("/projects/{project_id}", response_model=IncubatedProject, status_code=201)
def enroll_project(project_id: int, body: IncubationEnrollIn, db: Session = DB) -> dict[str, Any]:
    """Put an existing project into the incubator, at any stage but graduated (e.g. 预演台 joins at trial)."""
    project = incubator.enroll(db, project_id, stage=body.stage, reason=body.reason,
                               token_budget_value=body.token_budget,
                               idea=body.idea.model_dump(exclude_none=True) if body.idea else None, actor=_actor())
    return incubator.view(db, project)


@router.post("/projects/{project_id}/stage", response_model=IncubatedProject)
def move_project(project_id: int, body: IncubationMoveIn, db: Session = DB) -> dict[str, Any]:
    project = incubator.move(db, project_id, body.stage, reason=body.reason, force=body.force, actor=_actor())
    return incubator.view(db, project)


@router.post("/projects/{project_id}/evaluations", response_model=IncubatedProject)
def evaluate_project(project_id: int, body: IncubationEvaluationIn, db: Session = DB) -> dict[str, Any]:
    project = incubator.evaluate(db, project_id, score=body.score, notes=body.notes, actor=_actor())
    return incubator.view(db, project)


@router.patch("/projects/{project_id}", response_model=IncubatedProject)
def update_project(project_id: int, body: IncubationPatch, db: Session = DB) -> dict[str, Any]:
    project = incubator.update(db, project_id, token_budget_value=body.token_budget, clear_budget=body.clear_budget,
                               idea=body.idea.model_dump(exclude_none=True) if body.idea else None, actor=_actor())
    return incubator.view(db, project)


@router.get("/projects/{project_id}/usage", response_model=UsageDocOut)
def project_usage(project_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-177: the project's own usage document (使用说明.md, README.md, ...) from its default branch."""
    from app.models import Project
    from app.services import launch
    from app.services.errors import NotFound

    project = db.get(Project, project_id)
    if project is None:
        raise NotFound("project not found")
    return launch.usage(project)


# --------------------------------------------------------------------------- graduation (ADR-182)


@router.post("/projects/{project_id}/graduation/proposal", response_model=TaskRef, status_code=201)
def write_proposal(project_id: int, db: Session = DB) -> dict[str, Any]:
    """Start the graduation proposal task now (自动孵化 on: the platform does it by itself)."""
    return {"task_id": graduation.propose(db, project_id, actor=_actor()).id}


@router.post("/projects/{project_id}/graduation/approve", response_model=TaskRef, status_code=201)
def approve_graduation(project_id: int, body: GraduationApproveIn, db: Session = DB) -> dict[str, Any]:
    """The owner's OK: a task in the platform's own project builds it in as a switch module, off by default."""
    return {"task_id": graduation.approve(db, project_id, force=body.force, reason=body.reason, actor=_actor()).id}


@router.post("/projects/{project_id}/graduation/wants", response_model=IncubatedProject)
def owner_wants(project_id: int, body: GraduationWantsIn, db: Session = DB) -> dict[str, Any]:
    return incubator.view(db, graduation.set_owner_wants(db, project_id, body.wants, actor=_actor()))


@router.post("/projects/{project_id}/module", response_model=IncubatedProject)
def set_module(project_id: int, body: GraduationModuleIn, db: Session = DB) -> dict[str, Any]:
    return incubator.view(db, graduation.set_module(db, project_id, body.module, actor=_actor()))


@router.get("/rehearsal", response_model=RehearsalOut)
def rehearsal_stats(days: int = 60, db: Session = DB) -> dict[str, Any]:
    """ADR-183: 开工前预演 in shadow mode: predictions and hit rate."""
    return rehearsal.stats(db, days=max(1, min(days, 365)))


# --------------------------------------------------------------------------- portfolio (ADR-190)


@router.get("/costs", response_model=CostBoardOut)
def cost_board(db: Session = DB) -> dict[str, Any]:
    return portfolio.cost_board(db)


@router.get("/monthly", response_model=MonthlyOut)
def monthly_review(month: str = "", db: Session = DB) -> dict[str, Any]:
    """The month's review (default: this month so far), as data and Markdown."""
    if not month:
        from datetime import UTC, datetime

        local = datetime.now(UTC).astimezone(portfolio._zone(db))
        month = f"{local.year:04d}-{local.month:02d}"
    return portfolio.monthly(db, month)


@router.post("/projects/{project_id}/archive", response_model=IncubatedProject)
def archive_project(project_id: int, body: ArchiveIn, db: Session = DB) -> dict[str, Any]:
    return incubator.view(db, portfolio.archive(db, project_id, reason=body.reason, actor=_actor()))


@router.post("/projects/{project_id}/revive", response_model=IncubatedProject)
def revive_project(project_id: int, body: ReviveIn, db: Session = DB) -> dict[str, Any]:
    return incubator.view(db, portfolio.revive(db, project_id, to=body.stage, reason=body.reason,
                                               token_budget_value=body.token_budget, actor=_actor()))


# --------------------------------------------------------------------------- daily ideas (ADR-149)


@router.get("/ideas", response_model=IdeasOut)
def list_ideas(db: Session = DB) -> dict[str, Any]:
    """The idea pool, newest first."""
    last = db.get(AppSetting, ideas.LAST_ROUND_KEY)
    return {"ideas": list(reversed(ideas.pool(db))),
            "min_score": runtime_settings.get(db, "incubator_min_idea_score"),
            "daily_new": runtime_settings.get(db, "incubator_daily_new"),
            "ideas_at": runtime_settings.get(db, "incubator_ideas_at"),
            "last_round": str(last.value) if last is not None else None,
            "enabled": ideas.enabled(db)}


@router.post("/ideas", response_model=IdeaOut, status_code=201)
def add_idea(body: IdeaIn, db: Session = DB) -> dict[str, Any]:
    """The owner's own idea: it goes into the pool and the next round scores it (with a bonus)."""
    return ideas.add_owner_idea(db, body.model_dump(), actor=_actor())


@router.post("/ideas/round", response_model=RoundOut, status_code=201)
def start_round(db: Session = DB) -> dict[str, Any]:
    """Run a round now instead of waiting for tonight."""
    return {"conversation_id": ideas.start_round(db, actor=_actor()).id}


@router.post("/ideas/{idea_id}/found", response_model=FoundOut, status_code=201)
def found_idea(idea_id: int, db: Session = DB) -> dict[str, Any]:
    """The owner's 拍板: make this idea a project and start it (any score; the active cap still holds)."""
    return ideas.found(db, idea_id, actor=_actor())


@router.get("/brief", response_model=BriefOut)
def get_brief(db: Session = DB) -> dict[str, Any]:
    """The owner's work brief that every idea round reads, and the recent orders it also reads."""
    return {"brief": ideas.get_brief(db), "recent_orders": ideas.recent_orders(db)}


@router.put("/brief", response_model=BriefOut)
def put_brief(body: BriefIn, db: Session = DB) -> dict[str, Any]:
    return {"brief": ideas.set_brief(db, body.brief, actor=_actor()), "recent_orders": ideas.recent_orders(db)}


@router.post("/ideas/{idea_id}/status", response_model=IdeaOut)
def set_idea_status(idea_id: int, body: IdeaStatusIn, db: Session = DB) -> dict[str, Any]:
    return ideas.set_status(db, idea_id, body.status, actor=_actor())
