"""头脑风暴 (ADR-198): a light group discussion between agents about a small question."""

import shutil
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.conversations import ConversationOut
from app.api.deps import DB
from app.models import Conversation
from app.services import brainstorm as svc
from app.services import brainstorm_machines as bm
from app.services import chat_files, kickoff, localcopy, webpages
from app.services import conversations as conv_svc
from app.services.errors import DomainError, NotFound

router = APIRouter(prefix="/brainstorms", tags=["brainstorms"])


class BrainstormIn(BaseModel):
    topic: str = Field(min_length=1, max_length=20000)
    agent_ids: list[str] = Field(default_factory=list, max_length=svc.MAX_PARTICIPANTS)
    mode: str = Field(default="free", pattern="^(free|debate)$")
    rounds: int = Field(default=svc.DEFAULT_ROUNDS, ge=1, le=svc.MAX_ROUNDS)
    project_id: int | None = None
    # ADR-203: the owner's machines the agents may look at (admin only), and whether they may change them
    machine_ids: list[int] = Field(default_factory=list, max_length=20)
    allow_changes: bool = False


class BrainstormMachinesIn(BaseModel):
    machine_ids: list[int] = Field(default_factory=list, max_length=20)
    allow_changes: bool = False


class BrainstormFollowUpIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    rounds: int = Field(default=1, ge=1, le=svc.MAX_FOLLOW_UP_ROUNDS)


class ToIdeaIn(BaseModel):
    title: str = Field(default="", max_length=300)


class BrainstormProjectIn(BaseModel):
    name: str = Field(default="", max_length=120)
    wish: str = Field(default="", max_length=4000)
    start: bool = True


class ProjectRefOut(BaseModel):
    project_id: int
    name: str
    folder: str
    path: str   # where to go on: the goal's task, or the projects page


class BrainstormOut(ConversationOut):
    options: dict[str, Any]
    turns_done: int
    turns_total: int
    tokens: int
    summary: str


class BrainstormAgentOut(BaseModel):
    id: str
    name: str
    provider_id: str
    adapter: str


class BrainstormMachineOut(BaseModel):
    id: int
    name: str
    os: str
    connection: str
    status: str
    gpu: str = ""
    memory: str = ""
    last_error: str = ""


class BrainstormSetupOut(BaseModel):
    agents: list[BrainstormAgentOut]
    machines: list[BrainstormMachineOut]
    default_agent_ids: list[str]
    max_participants: int
    max_rounds: int
    default_rounds: int


class IdeaRefOut(BaseModel):
    idea_id: int
    title: str


def _admin(request: Request) -> bool:
    return getattr(request.state, "role", None) == "admin"


def _need_admin(request: Request) -> None:
    if not _admin(request):
        raise DomainError("只有管理员可以让 Agent 用算力机器", status=403, code="admin_only")


@router.get("/setup", response_model=BrainstormSetupOut)
def setup(request: Request, project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """Who can take part, and the default pick (two agents of different providers); the machines (admin only)."""
    from app.services.terminal_hub import hub

    return {"agents": [{"id": a.id, "name": a.display_name or a.id, "provider_id": a.provider_id, "adapter": a.adapter}
                       for a in svc.candidates(db, project_id)],
            "machines": bm.setup_list(db, hub.online) if _admin(request) else [],
            "default_agent_ids": svc.default_participants(db, project_id),
            "max_participants": svc.MAX_PARTICIPANTS, "max_rounds": svc.MAX_ROUNDS,
            "default_rounds": svc.DEFAULT_ROUNDS}


@router.get("", response_model=list[BrainstormOut])
def list_brainstorms(limit: int = Query(default=30, ge=0, le=100), db: Session = DB) -> list[dict[str, Any]]:
    return [svc.brainstorm_out(db, c, with_messages=False) for c in svc.recent(db, limit)]


@router.post("", status_code=201, response_model=BrainstormOut)
def start(request: Request, body: BrainstormIn, db: Session = DB) -> dict[str, Any]:
    if body.machine_ids:
        _need_admin(request)
    conv = svc.start(db, topic=body.topic, agent_ids=body.agent_ids, mode=body.mode, rounds=body.rounds,
                     project_id=body.project_id, machine_ids=body.machine_ids, allow_changes=body.allow_changes)
    return svc.brainstorm_out(db, conv)


@router.put("/{conv_id}/machines", response_model=BrainstormOut)
def set_machines(conv_id: int, request: Request, body: BrainstormMachinesIn, db: Session = DB) -> dict[str, Any]:
    """ADR-203: which machines this discussion's agents may use from now on (empty: none)."""
    _need_admin(request)
    conv = svc.get(db, conv_id)
    bm.set_machines(db, conv, body.machine_ids, body.allow_changes)
    return svc.brainstorm_out(db, conv)


@router.get("/{conv_id}", response_model=BrainstormOut)
def get_brainstorm(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.brainstorm_out(db, svc.get(db, conv_id))


@router.post("/{conv_id}/messages", status_code=201, response_model=BrainstormOut)
def follow_up(conv_id: int, body: BrainstormFollowUpIn, db: Session = DB) -> dict[str, Any]:
    return svc.brainstorm_out(db, svc.follow_up(db, conv_id, body.text, rounds=body.rounds))


@router.post("/{conv_id}/summarize", response_model=BrainstormOut)
def summarize(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.brainstorm_out(db, svc.summarize_now(db, conv_id))


@router.post("/{conv_id}/stop", response_model=BrainstormOut)
def stop(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.brainstorm_out(db, svc.stop(db, conv_id))


@router.post("/{conv_id}/to-idea", status_code=201, response_model=IdeaRefOut)
def to_idea(conv_id: int, body: ToIdeaIn, db: Session = DB) -> dict[str, Any]:
    from app.auth.token import current_actor

    idea = svc.to_idea(db, conv_id, title=body.title, actor=current_actor.get() or "admin")
    return {"idea_id": idea["id"], "title": idea["title"]}


def make_project(db: Session, conv: Conversation, *, name: str, wish: str, start: bool) -> dict[str, Any]:
    """ADR-231: found a new project on the discussion (快速开始): its handoff is the summary and the owner's words,
    the web pages go into the project folder as material. Pressed twice, it is the same project."""
    from app.api.projects import quick_start
    from app.models import Project
    from app.schemas import QuickStartIn

    db.refresh(conv, with_for_update=True)
    made = (conv.options or {}).get("project_made") or {}
    if made and db.get(Project, int(made["project_id"])) is not None:
        return made
    summary = svc.latest_summary(db, conv)
    if summary is None:
        raise DomainError("讨论还没有总结：等它总结完，或点“现在总结”，再建项目。", code="no_summary")
    name = " ".join(name.split()) or str((summary.data or {}).get("suggested_task") or "") or conv.title
    name = " ".join(name.split())[:120]
    out = quick_start(QuickStartIn(filename="handoff.md", content=svc.handoff(db, conv, name, wish), start=start), db)
    project = db.get(Project, out["project"].id)
    assert project is not None
    pages = webpages.of(db, conv.id)
    folder = localcopy.project_folder(project)
    if pages and folder is not None:
        dest = folder / "网页资料"
        dest.mkdir(parents=True, exist_ok=True)
        for n, p in enumerate(pages, 1):
            (dest / webpages.document_name(p, n)).write_text(webpages.document(p, n), encoding="utf-8")
            for k, image in enumerate(p.get("images") or [], 1):
                try:
                    shutil.copyfile(chat_files.path(str(image["token"]))[0], dest / webpages.image_name(n, k, image))
                except (OSError, NotFound):   # the upload is gone: the text still helps
                    continue
        kickoff.refresh(project.id, folder, force=True)
    goal = out.get("goal_task_id")
    made = {"project_id": project.id, "name": project.name, "folder": out["folder"],
            "path": f"/tasks/{goal}" if goal else "/projects"}
    conv.options = {**(conv.options or {}), "project_made": made}
    conv_svc._say(db, conv, f"已建成项目「{project.name}」" + ("，Agent 正在拆第一批任务。" if goal else "。"),
                  task_id=goal)
    return made


@router.post("/{conv_id}/to-project", status_code=201, response_model=ProjectRefOut)
def to_project(conv_id: int, body: BrainstormProjectIn, db: Session = DB) -> dict[str, Any]:
    return make_project(db, svc.get(db, conv_id), name=body.name, wish=body.wish, start=body.start)


@router.delete("/{conv_id}", status_code=204)
def delete(conv_id: int, db: Session = DB) -> Response:
    svc.delete(db, conv_id)
    return Response(status_code=204)
