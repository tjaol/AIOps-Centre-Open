"""The agents answer the owner's orders in words (ADR-138): the command centre's answer area."""

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.db import session_scope
from app.models import Conversation
from app.services import conversations as svc
from app.services import tasks as task_svc
from app.services.errors import DomainError

router = APIRouter(prefix="/conversations", tags=["conversations"])
STREAM_TICK = 0.3
STREAM_SECONDS = 600


class RelayIn(BaseModel):
    """ADR-267 接力: who makes, who checks (None = the platform picks), and whether it is delivered without asking."""
    maker: str | None = Field(default=None, max_length=64)
    checker: str | None = Field(default=None, max_length=64)
    merge: bool = False


class ConversationIn(BaseModel):
    project_id: int | None = None
    text: str = Field(default="", max_length=20000)
    task_ids: list[int] = Field(default_factory=list, max_length=100)
    developer_agent_id: str | None = None
    reviewer_agent_id: str | None = None
    review: bool = False   # ADR-222: the reviewer agent answers too (otherwise only on /审核)
    attachments: list[str] = Field(default_factory=list, max_length=10)   # ADR-223: upload tokens
    model: str = Field(default="", max_length=100)
    effort: str = Field(default="", max_length=20)
    mode: str = Field(default="", max_length=20)   # ADR-224
    relay: RelayIn | None = None   # ADR-267


class CardIn(BaseModel):
    """ADR-265..267: the owner's click on a card. align: go / change / skip; preview: ok / stop / fix; words: separate;
    relay: stop / show / more / switch; result: accept / almost / no."""
    action: str = Field(max_length=20)
    text: str = Field(default="", max_length=20000)
    answers: list[str] = Field(default_factory=list, max_length=3)   # align: per question, "" = the recommended one


class FollowUpIn(BaseModel):
    relay: RelayIn | None = None
    text: str = Field(default="", max_length=20000)
    reviewer_too: bool = False
    attachments: list[str] = Field(default_factory=list, max_length=10)


class ConversationPatch(BaseModel):
    """ADR-222 (/换, /项目, renaming): change who answers next, the project or the title."""
    developer_agent_id: str | None = None
    project_id: int | None = None
    title: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=100)   # ADR-223: "" = the agent's own
    effort: str | None = Field(default=None, max_length=20)
    archived: bool | None = None
    mode: str | None = Field(default=None, max_length=20)   # ADR-224: ask / plan / manual / accept_edits / auto


class PermissionIn(BaseModel):
    """ADR-224: the owner's answer on a risky step of the chat agent."""
    msg_id: int
    request_id: str = Field(max_length=100)
    allow: bool
    always: bool = False
    reason: str = Field(default="", max_length=300)


class ForgetAllowIn(BaseModel):
    key: str = Field(max_length=300)


class RevertIn(BaseModel):
    path: str = Field(min_length=1, max_length=1000)


class DeliverIn(BaseModel):
    title: str = Field(default="", max_length=300)


class ToTaskIn(BaseModel):
    title: str = Field(default="", max_length=300)
    start: bool = True
    project_id: int | None = None   # ADR-198: a brainstorm without a project picks one here


class ConversationMessageOut(BaseModel):
    id: int
    author: str
    agent_id: str | None
    agent_name: str
    role: str
    kind: str
    text: str
    data: dict[str, Any]
    task_id: int | None
    status: str
    created_at: datetime
    updated_at: datetime


class ConversationTaskOut(BaseModel):
    id: int
    title: str
    state: str


class DeliveredOut(BaseModel):
    task_id: int
    commit: str


class ConversationOut(BaseModel):
    id: int
    project_id: int | None
    title: str
    kind: str
    developer_agent_id: str | None
    reviewer_agent_id: str | None
    developer_name: str
    reviewer_name: str
    created_at: datetime
    updated_at: datetime
    tasks: list[ConversationTaskOut]
    thinking: bool
    model: str = ""
    effort: str = ""
    archived: bool = False
    mode: str = "ask"
    allow: list[str] = Field(default_factory=list)
    delivered: list[DeliveredOut] = Field(default_factory=list)
    last: str
    messages: list[ConversationMessageOut]


@router.get("", response_model=list[ConversationOut])
def list_conversations(project_id: int | None = None, limit: int = Query(default=20, ge=0, le=100),
                       archived: bool | None = None, db: Session = DB) -> list[dict[str, Any]]:
    """`archived=false` leaves out archived chats, `true` lists only them (ADR-223); omitted lists all."""
    return [svc.conversation_out(db, c, with_messages=False) for c in svc.recent(db, project_id, limit, archived)]


class UploadOut(BaseModel):
    token: str
    name: str
    size: int
    type: str


@router.post("/uploads", status_code=201, response_model=UploadOut)
async def upload(file: UploadFile) -> dict[str, Any]:
    """ADR-223: a picture or document dragged, pasted or picked in the chat's input box (at most 20 MB)."""
    from app.services import chat_files

    data = await file.read(chat_files.MAX_BYTES + 1)
    return await run_in_threadpool(chat_files.save, file.filename or "file", data, file.content_type or "")


@router.get("/uploads/{token}")
def download(token: str) -> FileResponse:
    """ADR-223: an upload, for the chat to show (pictures inline, other files as a download)."""
    from app.services import chat_files

    path, meta = chat_files.path(token)
    if not path.exists():
        raise DomainError("附件已不在了。", code="attachment_gone", status=404)
    return FileResponse(path, media_type=str(meta.get("type") or "application/octet-stream"),
                        filename=str(meta["name"]), content_disposition_type="inline")


@router.get("/files", response_model=list[str])
def project_files(project_id: int, q: str = Query(default="", max_length=200)) -> list[str]:
    """ADR-223 "@": the project's files matching what was typed after @."""
    from app.services import chat_files

    return chat_files.project_files(project_id, q)


@router.post("", status_code=201, response_model=ConversationOut)
def create_conversation(body: ConversationIn, db: Session = DB) -> dict[str, Any]:
    conv = svc.create(db, project_id=body.project_id, text=body.text, task_ids=body.task_ids,
                      developer_agent_id=body.developer_agent_id, reviewer_agent_id=body.reviewer_agent_id,
                      review=body.review, attachments=body.attachments, model=body.model, effort=body.effort,
                      mode=body.mode, relay=body.relay.model_dump() if body.relay else None)
    return svc.conversation_out(db, conv)


@router.get("/{conv_id}", response_model=ConversationOut)
def get_conversation(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.conversation_out(db, svc.get(db, conv_id))


@router.post("/{conv_id}/messages", status_code=201, response_model=ConversationOut)
def follow_up(conv_id: int, body: FollowUpIn, db: Session = DB) -> dict[str, Any]:
    from app.auth.token import current_actor

    return svc.conversation_out(db, svc.follow_up(db, conv_id, body.text, reviewer_too=body.reviewer_too,
                                                  actor=current_actor.get() or "admin",
                                                  attachments=body.attachments,
                                                  relay=body.relay.model_dump() if body.relay else None))


@router.post("/{conv_id}/cards/{msg_id}", response_model=ConversationOut)
def answer_card(conv_id: int, msg_id: int, body: CardIn, db: Session = DB) -> dict[str, Any]:
    """ADR-265..267: a button on a card (a message with `data.card`) in the conversation."""
    from app.services import cards

    return svc.conversation_out(db, cards.answer(db, conv_id, msg_id, body.action, text=body.text,
                                                 answers=body.answers))


@router.patch("/{conv_id}", response_model=ConversationOut)
def update_conversation(conv_id: int, body: ConversationPatch, db: Session = DB) -> dict[str, Any]:
    return svc.conversation_out(db, svc.change(db, conv_id, developer_agent_id=body.developer_agent_id,
                                               project_id=body.project_id, title=body.title, model=body.model,
                                               effort=body.effort, archived=body.archived, mode=body.mode))


@router.post("/{conv_id}/permission", response_model=ConversationOut)
def answer_permission(conv_id: int, body: PermissionIn, db: Session = DB) -> dict[str, Any]:
    """ADR-224: 允许 / 本对话总是允许 / 拒绝 on the card of a step that waits for the owner."""
    return svc.conversation_out(db, svc.answer_permission(db, conv_id, body.msg_id, body.request_id,
                                                          allow=body.allow, always=body.always, reason=body.reason))


@router.post("/{conv_id}/allow/forget", response_model=ConversationOut)
def forget_allow(conv_id: int, body: ForgetAllowIn, db: Session = DB) -> dict[str, Any]:
    return svc.conversation_out(db, svc.forget_allow(db, conv_id, body.key))


class ChatFileChange(BaseModel):
    path: str
    status: str
    added: int | None = None
    removed: int | None = None
    patch: str = ""
    cut: bool = False


class ChatChangesOut(BaseModel):
    base: str
    branch: str
    files: list[ChatFileChange]
    added: int
    removed: int
    delivered: list[DeliveredOut]


@router.get("/{conv_id}/diff", response_model=ChatChangesOut)
def chat_diff(conv_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-224: what the chat agent changed in this conversation's worktree, file by file (not delivered yet)."""
    from app.services import chat_work

    return chat_work.changes(svc.get(db, conv_id))


@router.post("/{conv_id}/revert", response_model=ChatChangesOut)
def chat_revert(conv_id: int, body: RevertIn, db: Session = DB) -> dict[str, Any]:
    """ADR-224: undo one file's changes."""
    from app.services import chat_work

    return chat_work.revert(db, conv_id, body.path)


@router.post("/{conv_id}/deliver", status_code=201, response_model=ConversationOut)
def chat_deliver(conv_id: int, body: DeliverIn, db: Session = DB) -> dict[str, Any]:
    """ADR-224 一键交付: commit the changes and start a task from them (tests, review, approval, merge / PR)."""
    from app.auth.token import current_actor
    from app.services import chat_work

    return svc.conversation_out(db, chat_work.deliver(db, conv_id, body.title, actor=current_actor.get() or "admin"))


@router.post("/{conv_id}/review", status_code=201, response_model=ConversationOut)
def ask_review(conv_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-222 (/审核): the reviewer agent checks the latest answer."""
    return svc.conversation_out(db, svc.ask_review(db, conv_id))


@router.post("/{conv_id}/stop", response_model=ConversationOut)
def stop(conv_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-222 (/停, Esc): stop the answers being written in this conversation."""
    return svc.conversation_out(db, svc.stop(db, conv_id))


@router.get("/{conv_id}/stream")
async def stream(conv_id: int, request: Request, db: Session = DB) -> StreamingResponse:
    """ADR-222: the conversation as server-sent events, sent again whenever it changes (an answer being written
    grows several times a second). Ends after STREAM_SECONDS; the page reconnects."""
    svc.get(db, conv_id)   # 404 before the stream starts
    db.close()

    def snapshot(seen: str) -> tuple[str, str | None]:
        with session_scope() as s:
            mark = svc.fingerprint(s, conv_id)
            if mark == seen:
                return seen, None
            conv = s.get(Conversation, conv_id)
            if conv is None:
                return mark, "null"
            out = ConversationOut.model_validate(svc.conversation_out(s, conv)).model_dump_json()
            return mark, out

    async def events() -> AsyncIterator[str]:
        seen, quiet, start = "", 0.0, time.monotonic()
        while time.monotonic() - start < STREAM_SECONDS:
            if await request.is_disconnected():
                return
            seen, body = await run_in_threadpool(snapshot, seen)
            if body == "null":
                yield "event: gone\ndata: {}\n\n"
                return
            if body is not None:
                quiet = 0.0
                yield f"data: {body}\n\n"
            else:
                quiet += STREAM_TICK
                if quiet >= 15:   # a comment line keeps proxies from closing a quiet stream
                    quiet = 0.0
                    yield ": keep-alive\n\n"
            await asyncio.sleep(STREAM_TICK)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/{conv_id}/to-task", status_code=201, response_model=ConversationOut)
def to_task(conv_id: int, body: ToTaskIn, db: Session = DB) -> dict[str, Any]:
    """Turn a question into work: the task the agent suggested (or the owner's words), linked to this
    conversation so its progress and conclusion show up here."""
    conv = svc.get(db, conv_id)
    if conv.project_id is None and body.project_id is not None:
        from app.models import Project
        from app.services.errors import NotFound

        if db.get(Project, body.project_id) is None:
            raise NotFound(f"project {body.project_id} not found")
        conv.project_id = body.project_id
    if conv.project_id is None:
        raise DomainError("this conversation has no project", code="no_project")
    title = body.title.strip()
    if not title:
        from sqlalchemy import select

        from app.models import ConversationMessage as M

        suggested = [m.data.get("suggested_task") for m in db.scalars(
            select(M).where(M.conversation_id == conv.id, M.author == "agent").order_by(M.id.desc()))
            if (m.data or {}).get("suggested_task")]
        title = str(suggested[0]) if suggested else conv.title
    owner_words = "\n\n".join(m["text"] for m in svc.history(db, conv.id, 2**62) if m["who"] == "owner")
    from app.services import brainstorm_machines as bm

    machines = bm.machine_ids(conv) if conv.kind == "brainstorm" else []
    extra = ""
    if conv.kind == "brainstorm":   # ADR-203: the summary and the machines it looked at go with the work
        from app.services import brainstorm as bs_svc

        summary = bs_svc.latest_summary(db, conv)
        extra = (f"\n\n讨论总结：\n{summary.text}" if summary is not None else "") + \
            (f"\n\n{bm.profile_text(db, machines)}" if machines else "")
    task = task_svc.create_task(db, {
        "project_id": conv.project_id, "title": title[:300],
        "description": f"{title}\n\n来自对话 #{conv.id}：\n{owner_words}{extra}"[:20000], "acceptance_criteria": [],
        "submit": True, "metadata_json": {"source": "conversation", "conversation_id": conv.id,
                                          **({"machines": machines} if machines else {})},
    })
    if conv.kind == "question":
        conv.kind = "task"   # a brainstorm stays a brainstorm (ADR-198), with the task linked to it
    if body.start:
        task = task_svc.start_task(db, task.id)
    svc._say(db, conv, f"已把它建成任务 #{task.id}，进度会写在这里，完成后给你结论。", task_id=task.id,
             data={"task_ids": [task.id]})
    return svc.conversation_out(db, conv)


class WorkbenchItem(BaseModel):
    at: datetime
    task_id: int | None = None
    type: str
    detail: dict[str, Any] = Field(default_factory=dict)


class WorkbenchExplain(BaseModel):
    headline: str = ""
    cause: str = ""
    fix: str = ""


class WorkbenchTask(BaseModel):
    id: int
    title: str
    state: str
    reason: str = ""
    agents: dict[str, str | None] = Field(default_factory=dict)
    updated_at: datetime
    explain: WorkbenchExplain | None = None
    machines: list[dict[str, Any]]


class WorkbenchTerminal(BaseModel):
    id: int
    task_id: int
    machine_name: str
    status: str
    controller: str
    updated_at: datetime
    screen: str = ""


class WorkbenchFile(BaseModel):
    path: str
    added: int | None = None
    removed: int | None = None


class WorkbenchChange(BaseModel):
    task_id: int
    title: str
    commit: str = ""
    files: list[WorkbenchFile]


class WorkbenchSources(BaseModel):
    topics: list[str]
    read: list[str]
    videos: list[str]


class WorkbenchOut(BaseModel):
    conversation_id: int
    timeline: list[WorkbenchItem]
    tasks: list[WorkbenchTask]
    terminals: list[WorkbenchTerminal]
    changes: list[WorkbenchChange]
    sources: WorkbenchSources
    active: bool


@router.get("/{conv_id}/workbench", response_model=WorkbenchOut)
def workbench(conv_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-222 step 3: the right-hand workbench — progress, tasks, terminals, changes and sources of one chat."""
    from app.services import workbench as wb

    return wb.build(db, conv_id)
