"""ADR-231: the browser extension: see something on a web page, ask about it, discuss it, make it a project.

`manage` is for the platform's own page (admin): allow a browser, list and disconnect them.
`public` is for the extension. Its token opens these routes and nothing else, and they show only what was started
from the extension: no other conversations, no projects, no settings, no machines."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth.token import bearer, current_actor
from app.config import get_settings
from app.models import Conversation, ConversationMessage, VideoNote
from app.services import account_models, answer_speed, client_errors, idle, runtime_settings, videos, voice, webpages
from app.services import brainstorm as bs_svc
from app.services import browser_ext as svc
from app.services import conversations as conv_svc
from app.services.errors import DomainError, NotFound

SOURCE = "extension"

manage = APIRouter(prefix="/browser-extension", tags=["extension"])
public = APIRouter(prefix="/ext", tags=["extension"])


# --------------------------------------------------------------------------- the platform's page


class ExtBrowser(BaseModel):
    id: str
    name: str
    created_at: datetime
    last_used_at: datetime


class ExtWaiting(BaseModel):
    code: str
    name: str


class ExtOverview(BaseModel):
    folder: str   # to load the extension from
    browsers: list[ExtBrowser]
    waiting: list[ExtWaiting]


class ExtApproveIn(BaseModel):
    code: str = Field(min_length=6, max_length=6)


class ExtApproveOut(BaseModel):
    name: str


@manage.get("", response_model=ExtOverview)
def overview(db: Session = DB) -> dict[str, Any]:
    return svc.overview(db)


@manage.post("/approve", response_model=ExtApproveOut)
def approve(body: ExtApproveIn, db: Session = DB) -> dict[str, Any]:
    return svc.approve(db, body.code, current_actor.get())


@manage.delete("/browsers/{browser_id}", status_code=204)
def disconnect(browser_id: str, db: Session = DB) -> Response:
    svc.disconnect(db, browser_id, current_actor.get())
    return Response(status_code=204)


# --------------------------------------------------------------------------- connecting the extension


class PairIn(BaseModel):
    name: str = Field(default="", max_length=100)


class PairOut(BaseModel):
    device_code: str
    code: str
    expires_at: datetime


class PairPollIn(BaseModel):
    device_code: str = Field(min_length=20, max_length=100)


class PairPollOut(BaseModel):
    status: str   # waiting / approved
    token: str


@public.post("/pair", response_model=PairOut, status_code=201)
def pair(body: PairIn, db: Session = DB) -> dict[str, Any]:
    return svc.ask(db, body.name)


@public.post("/pair/poll", response_model=PairPollOut)
def pair_poll(body: PairPollIn, db: Session = DB) -> dict[str, Any]:
    return svc.collect(db, body.device_code)


async def _signed_in(request: Request, authorization: str | None = Header(default=None)) -> str:
    # Async, like require_auth: the actor set here is then visible to the endpoint. A wrong token is not counted
    # as a failed login: it cannot be guessed (256 bits), and a browser the owner disconnected, still open on
    # the same PC, would lock the owner out of the platform.
    from starlette.concurrency import run_in_threadpool

    from app.db import session_scope

    def lookup() -> dict[str, Any] | None:
        with session_scope() as s:
            return svc.browser_for(s, bearer(authorization))

    browser = await run_in_threadpool(lookup)
    if browser is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "插件还没连接平台，或者已被断开。")
    request.state.browser = browser
    current_actor.set(f"extension:{browser['id']}")
    # ADR-254: like require_auth: a change is a person at work, an error report is not
    if request.method != "GET" and not request.url.path.endswith("/errors") and get_settings().background_loops:
        await run_in_threadpool(idle.watch.person)
    return str(browser["id"])


SIGNED_IN = [Depends(_signed_in)]


# --------------------------------------------------------------------------- what the extension shows


class ExtImageIn(BaseModel):
    token: str = Field(max_length=64)
    alt: str = Field(default="", max_length=2000)


class ExtLinkIn(BaseModel):
    title: str = Field(max_length=1000)
    url: str = Field(max_length=4000)


class PageIn(BaseModel):
    url: str = Field(default="", max_length=4000)
    title: str = Field(default="", max_length=1000)
    selection: str = Field(default="", max_length=20_000)
    text: str = Field(default="", max_length=200_000)
    images: list[ExtImageIn] = Field(default_factory=list, max_length=webpages.MAX_IMAGES)   # sent to /images first
    videos: list[str] = Field(default_factory=list, max_length=webpages.MAX_VIDEOS)   # to be watched (ADR-209)
    captions: str = Field(default="", max_length=400_000)   # of the video this page is, "[m:ss] words" (ADR-234)
    links: list[ExtLinkIn] = Field(default_factory=list, max_length=300)   # what the page links to (ADR-249)
    captions_missing: bool = False   # the owner wanted them, the page has none


class ExtAskIn(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)
    page: PageIn | None = None
    watch_video: bool = False   # extension 1.0: the page itself is a video, watch it
    lang: str = Field(default="", pattern="^(zh|en)?$")   # the panel's language, which the answers follow (ADR-240)
    speed: str = Field(default="auto", pattern="^(auto|fast|deep)$")   # ADR-250


class ExtDiscussIn(BaseModel):
    text: str = Field(default="", max_length=10_000)
    page: PageIn | None = None
    from_id: int | None = None   # carry on from this chat: its pages and what was said
    mode: str = Field(default="free", pattern="^(free|debate)$")
    rounds: int = Field(default=bs_svc.DEFAULT_ROUNDS, ge=1, le=bs_svc.MAX_ROUNDS)
    watch_video: bool = False
    lang: str = Field(default="", pattern="^(zh|en)?$")
    speed: str = Field(default="auto", pattern="^(auto|fast|deep)$")


class ExtAgainIn(BaseModel):
    speed: str = Field(pattern="^(fast|deep)$")


class ExtTitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)


class ExtProjectIn(BaseModel):
    name: str = Field(default="", max_length=120)
    wish: str = Field(default="", max_length=4000)
    start: bool = True


class ExtPageOut(BaseModel):
    url: str
    title: str
    selection: str
    chars: int
    images: int = 0
    caption_chars: int = 0


class ExtRouteOut(BaseModel):
    """ADR-250: how this answer is made."""
    kind: str   # quick / search / think / deep
    word: str   # what the kind was read off
    want: str   # auto, or what the owner chose: fast / deep
    model: str   # as people say it; "" = the agent's own default
    strong: bool   # the thinking one, which takes longer
    own: bool   # the owner picked the model for this chat on the platform
    fallback: bool   # the picked model did not work: the agent's own default


class ExtMessageOut(BaseModel):
    id: int
    author: str
    agent_name: str
    kind: str
    side: str
    round: int
    text: str
    status: str
    simulated: bool   # written by a Mock agent: must never pass for a real answer
    pages: list[ExtPageOut]
    created_at: datetime
    route: ExtRouteOut | None = None
    stage: str = ""   # while it is not done: queued / video / think / search / read / write
    detail: str = ""   # what is searched for or read
    seconds: int = 0   # since the question, or how long the answer took


class ExtItemOut(BaseModel):
    id: int
    kind: str   # chat / brainstorm
    title: str
    path: str   # on the platform
    thinking: bool
    updated_at: datetime
    turns_done: int = 0
    turns_total: int = 0
    summarized: bool = False
    suggested_title: str = ""
    discussion_id: int | None = None   # a chat that was taken to a discussion
    project_id: int | None = None
    project_path: str = ""
    idea_id: int | None = None
    discarded: bool = False   # "不值得": out of the panel's list
    messages: list[ExtMessageOut]


class ExtImageOut(BaseModel):
    token: str


class ExtVoiceIn(BaseModel):
    lang: str = Field(default="zh", pattern="^(zh|en)$")


class ExtVoiceOut(BaseModel):
    state: str   # missing / preparing / ready / failed
    done: int   # bytes of the model that are here
    total: int
    error: str


class ExtSpokenOut(BaseModel):
    text: str


class ExtVideosIn(BaseModel):
    urls: list[str] = Field(max_length=webpages.MAX_VIDEOS)


class ExtVideoIn(BaseModel):
    url: str = Field(min_length=8, max_length=4000)
    title: str = Field(default="", max_length=1000)
    captions: str = Field(default="", max_length=400_000)
    again: bool = False
    lang: str = Field(default="", pattern="^(zh|en)?$")


class ExtFrameOut(BaseModel):
    file: str
    t: float
    text: str   # what the vision model saw


class ExtVideoOut(BaseModel):
    """A video of the platform's 视频 page: read once, the same on both sides (ADR-244)."""
    ref: str
    path: str
    url: str
    title: str
    status: str   # saved / pending / running / vision / summarize / ready / failed
    stage: str
    summary_level: str
    source_name: str
    gist: str
    summary: str
    overview: str
    frames: list[ExtFrameOut]
    note: str   # what is missing, and why
    error: str


class ExtMeOut(BaseModel):
    name: str
    agents: list[str]   # who a discussion would ask


class ExtProjectOut(BaseModel):
    project_id: int
    name: str
    folder: str
    path: str


class ExtIdeaOut(BaseModel):
    idea_id: int
    title: str


def _get(db: Session, conv_id: int, kind: str | None = None) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if conv is None or (conv.options or {}).get("source") != SOURCE or (
            kind is not None and (conv.kind == bs_svc.KIND) != (kind == "brainstorm")):
        raise NotFound("这段对话不在了，或者不是从插件里开始的。")
    return conv


def _live_text(m: dict[str, Any]) -> str:
    if m["text"] or m["status"] != "running":
        return str(m["text"])
    return str((m["data"].get("live") or {}).get("text") or "")


def _stage(m: dict[str, Any]) -> tuple[str, str]:
    """What an answer that is not there yet is doing (ADR-250)."""
    data = m["data"]
    if m["status"] == "pending":
        return ("video", str(data.get("video_stage") or "")) if data.get("video_waiting") else ("queued", "")
    if m["status"] != "running":
        return "", ""
    live = data.get("live") or {}
    if live.get("text"):
        return "write", ""
    if not live.get("steps"):
        return "think", ""
    last = live["steps"][-1]
    return "search" if last.get("tool") in ("WebSearch", "web_search") else "read", str(last.get("detail") or "")[:120]


def _progress(m: dict[str, Any]) -> dict[str, Any]:
    data = m["data"]
    stage, detail = _stage(m)
    timing = data.get("timing") or {}
    seconds = float(timing.get("wait") or 0) + float(timing.get("agent") or 0) if m["status"] == "done" else (
        datetime.now(UTC) - m["created_at"]).total_seconds() if stage else 0
    r = data.get("route")
    model = str(data.get("model") or (r or {}).get("model") or "")
    return {"stage": stage, "detail": detail, "seconds": max(0, round(seconds)), "route": r and {
        "kind": r["kind"], "word": r["word"], "want": r["want"], "model": answer_speed.label(model),
        "strong": bool(r["effort"]) and account_models.guess_level(str(r["model"])) >= answer_speed.STRONG,
        "own": bool(r.get("own")), "fallback": bool(r.get("fallback"))}}


def _item(db: Session, conv: Conversation, *, with_messages: bool = True) -> dict[str, Any]:
    out = conv_svc.conversation_out(db, conv)
    opts = conv.options or {}
    brainstorm = conv.kind == bs_svc.KIND
    messages = [m for m in out["messages"] if m["status"] != "skipped"]
    summary = bs_svc.latest_summary(db, conv) if brainstorm else None
    turns = [m for m in messages if m["author"] == "agent"] if brainstorm else []
    made = opts.get("project_made") or {}
    return {
        "id": conv.id, "kind": "brainstorm" if brainstorm else "chat", "title": conv.title,
        "path": f"/brainstorm?id={conv.id}" if brainstorm else f"/answers/{conv.id}",
        "thinking": out["thinking"], "updated_at": conv.updated_at,
        "turns_done": sum(1 for m in turns if m["status"] in ("done", "failed")), "turns_total": len(turns),
        "summarized": summary is not None,
        "suggested_title": str((summary.data or {}).get("suggested_task") or "") if summary is not None else "",
        "discussion_id": opts.get("discussion_id"), "project_id": made.get("project_id"),
        "project_path": str(made.get("path") or ""), "idea_id": opts.get("idea_id"),
        "discarded": bool(opts.get("discarded")),
        "messages": [{"id": m["id"], "author": m["author"], "agent_name": m["agent_name"], "kind": m["kind"],
                      "side": str(m["data"].get("side") or ""), "round": int(m["data"].get("round") or 0),
                      "text": _live_text(m), "status": m["status"],
                      "simulated": m["data"].get("adapter") == "mock", "created_at": m["created_at"], **_progress(m),
                      "pages": [{**p, "images": len(p.get("images") or [])} for p in m["data"].get("pages") or []]}
                     for m in messages] if with_messages else [],
    }


def _pages(body: ExtAskIn | ExtDiscussIn) -> list[dict[str, Any]]:
    p = body.page
    if p is None:
        return []
    page = webpages.page(p.url, p.title, p.selection, p.text)
    if p.images:
        page["images"] = webpages.images([(i.token, i.alt) for i in p.images])
    if found := webpages.links([(x.title, x.url) for x in p.links]):
        page["links"] = found
    if captions := webpages.clean(p.captions, webpages.MAX_CAPTIONS):
        page.update(captions=captions, captions_cut=len(p.captions) > webpages.MAX_CAPTIONS)
    elif p.captions_missing:
        page["captions_missing"] = True
    # a known video site's address goes into the owner's words (_words); any other is kept with the page
    if other := [u for u in _videos(body) if not videos.find_links(u)]:
        page["watch"] = other
    return [page]


def _asked(db: Session, conv: Conversation, lang: str, speed: str) -> dict[str, Any]:
    """The conversation after the owner's words went in, with the language they want the answer in and how it is
    answered (ADR-250)."""
    conv.options = {**(conv.options or {}), "speed": speed}
    db.flush()
    answer_speed.plan(db, conv)
    if lang:
        said = db.scalar(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner")
            .order_by(ConversationMessage.id.desc()).limit(1))
        if said is not None:
            said.data = {**(said.data or {}), "lang": lang}
            db.flush()
    return _item(db, conv)


def _videos(body: ExtAskIn | ExtDiscussIn) -> list[str]:
    p = body.page
    if p is None:
        return []
    asked = [webpages.clean(u, 2000).replace("\n", "") for u in p.videos] or ([p.url] if body.watch_video else [])
    return [u for u in dict.fromkeys(asked) if webpages.public_link(u)]


def _words(body: ExtAskIn | ExtDiscussIn, text: str = "") -> str:
    """The owner's words; a video's address goes into them, which is what makes the platform watch it."""
    return "\n".join([text or body.text.strip(), *[u for u in _videos(body) if videos.find_links(u)]]).strip()


@public.get("/me", response_model=ExtMeOut, dependencies=SIGNED_IN)
def me(request: Request, db: Session = DB) -> dict[str, Any]:
    return {"name": request.state.browser["name"],
            "agents": [conv_svc._name(db, a) for a in bs_svc.default_participants(db)]}


@public.post("/errors", dependencies=SIGNED_IN)
def errors(body: client_errors.ClientErrorsIn, db: Session = DB) -> dict[str, int]:
    """What broke in the extension itself, sent by it (errors.js, ADR-253)."""
    return {"noted": client_errors.take(db, "extension", body)}


@public.delete("/me", status_code=204, dependencies=SIGNED_IN)
def leave(request: Request, db: Session = DB) -> Response:
    svc.disconnect(db, request.state.browser["id"], current_actor.get())
    return Response(status_code=204)


@public.get("/items", response_model=list[ExtItemOut], dependencies=SIGNED_IN)
def items(db: Session = DB) -> list[dict[str, Any]]:
    rows = db.scalars(select(Conversation).where(Conversation.options.contains({"source": SOURCE}),
                                                     ~Conversation.options.contains({"discarded": True}))
                      .order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(20))
    return [_item(db, c, with_messages=False) for c in rows]


@public.get("/items/{conv_id}", response_model=ExtItemOut, dependencies=SIGNED_IN)
def item(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return _item(db, _get(db, conv_id))


@public.patch("/items/{conv_id}", response_model=ExtItemOut, dependencies=SIGNED_IN)
def rename(conv_id: int, body: ExtTitleIn, db: Session = DB) -> dict[str, Any]:
    """ADR-238: the title is only a name in the lists; what the owner asked stays as it was."""
    conv = _get(db, conv_id)
    title = " ".join(webpages.clean(body.title, 300).split())
    if not title:
        raise DomainError("标题不能是空的。", code="empty_title")
    conv.title = title
    db.flush()
    return _item(db, conv)


@public.post("/images", response_model=ExtImageOut, status_code=201, dependencies=SIGNED_IN)
async def image(file: UploadFile) -> dict[str, Any]:
    """ADR-233: a picture from the page, before the question that carries it."""
    from starlette.concurrency import run_in_threadpool

    return await run_in_threadpool(webpages.save_image, await file.read(webpages.MAX_IMAGE_BYTES + 1))


def _video(note: VideoNote) -> dict[str, Any]:
    v = videos.note_out(note)
    seen = v["vision"] or {"overview": "", "items": []}
    said = {round(float(x.get("t") or 0)): str(x.get("text") or "") for x in seen["items"]}
    notes = [v["note"], v["vision_error"], "" if v["frames"] else v["frames_error"]]
    return {**{k: v[k] for k in ("url", "title", "status", "stage", "summary_level", "source_name", "gist", "summary",
                                 "error")},
            "ref": videos.ref(note), "path": f"/videos?id={note.id}", "overview": seen["overview"],
            "frames": [{"file": f["file"], "t": f["t"] or 0, "text": said.get(round(float(f["t"] or 0)), "")}
                       for f in v["frames"]],
            "note": " ".join(n for n in notes if n)}


@public.post("/videos/look", response_model=list[ExtVideoOut | None], dependencies=SIGNED_IN)
def look_videos(body: ExtVideosIn, db: Session = DB) -> list[dict[str, Any] | None]:
    """What the platform already knows about the videos of a page. Starts nothing."""
    return [_video(n) if (n := videos.known(db, u)) is not None else None for u in body.urls]


@public.post("/videos", response_model=ExtVideoOut, status_code=201, dependencies=SIGNED_IN)
def watch_video(body: ExtVideoIn, db: Session = DB) -> dict[str, Any]:
    """Understand this video, as the 视频 page does. The subtitles the page shows come along: the site may refuse the
    platform, and it is faster."""
    if not videos.enabled(db):
        raise DomainError("视频理解在平台的设置里关着（「视频」页 → 设置）。", code="video_disabled")
    if not webpages.public_link(body.url):
        raise DomainError("这个视频的地址平台打不开。", code="not_public")
    note = videos.add(db, body.url)
    if body.lang and note.status == "pending" and not note.summary:
        note.meta = {**(note.meta or {}), "lang": body.lang}
    before = note.status
    page = {"url": body.url, "title": videos.page_title(webpages.clean(body.title, 300)),
            "captions": webpages.clean(body.captions, webpages.MAX_CAPTIONS)}
    videos.take_captions(db, [note], [page])
    if note.status == before and (note.status == "failed" or (body.again and note.status == "ready")):
        videos.retry(db, note.id)
    db.flush()
    db.refresh(note)
    return _video(note)


@public.get("/videos/{ref}", response_model=ExtVideoOut, dependencies=SIGNED_IN)
def one_video(ref: str, db: Session = DB) -> dict[str, Any]:
    return _video(videos.by_ref(db, ref))


@public.get("/videos/{ref}/frames/{name}", response_class=Response, dependencies=SIGNED_IN,
            responses={200: {"content": {"image/jpeg": {}}}})
def video_frame(ref: str, name: str, db: Session = DB) -> Response:
    from app.api.videos import frame

    return frame(videos.by_ref(db, ref).id, name)


@public.get("/voice", response_model=ExtVoiceOut, dependencies=SIGNED_IN)
def voice_status() -> dict[str, Any]:
    return voice.status()


@public.post("/voice", response_model=ExtVoiceOut, dependencies=SIGNED_IN)
def voice_prepare(body: ExtVoiceIn, db: Session = DB) -> dict[str, Any]:
    """ADR-241: the first press of the microphone gets the speech model onto this computer."""
    return voice.prepare(body.lang, str(runtime_settings.get(db, "video_proxy") or ""))


@public.post("/voice/text", response_model=ExtSpokenOut, dependencies=SIGNED_IN)
async def voice_text(file: UploadFile, lang: str = Form(default="zh", pattern="^(zh|en)$")) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    return {"text": await run_in_threadpool(voice.transcribe, await file.read(voice.MAX_BYTES + 1), lang)}


@public.post("/chats", response_model=ExtItemOut, status_code=201, dependencies=SIGNED_IN)
def ask(body: ExtAskIn, db: Session = DB) -> dict[str, Any]:
    pages = _pages(body)
    videos.keep(db, pages)
    conv = conv_svc.create(db, project_id=None, text=_words(body), pages=pages)
    conv.options = {**(conv.options or {}), "source": SOURCE}
    return _asked(db, conv, body.lang, body.speed)


@public.post("/items/{conv_id}/messages", response_model=ExtItemOut, status_code=201, dependencies=SIGNED_IN)
def say(conv_id: int, body: ExtAskIn, db: Session = DB) -> dict[str, Any]:
    conv = _get(db, conv_id)
    pages = _pages(body)
    videos.keep(db, pages)
    seen = {p["url"]: p for p in webpages.of(db, conv.id)}
    latest = next(reversed(seen), None)
    # The page the conversation is already about is not sent again unless something is new on it. Another one is, also
    # when it was here before: "this page" is the one the owner is on now.
    pages = [p for p in pages if (old := seen.get(p["url"])) is None or p["url"] != latest or webpages.changed(old, p)
             or (p["selection"] and p["selection"] != old.get("selection")) or (p["text"] and not old.get("text"))
             or p.get("images") or p.get("watch") or (p.get("captions") and not old.get("captions"))]
    if conv.kind == bs_svc.KIND:
        bs_svc.follow_up(db, conv.id, _words(body), pages=pages)
    else:
        conv_svc.follow_up(db, conv.id, _words(body), actor=current_actor.get(), pages=pages)
    return _asked(db, conv, body.lang, body.speed)


@public.post("/items/{conv_id}/again", response_model=ExtItemOut, status_code=201, dependencies=SIGNED_IN)
def again(conv_id: int, body: ExtAgainIn, db: Session = DB) -> dict[str, Any]:
    """ADR-250: the platform read the question wrong, or the owner does not want to wait."""
    conv = conv_svc.again(db, _get(db, conv_id, "chat").id, body.speed)
    answer_speed.plan(db, conv)
    return _item(db, conv)


@public.post("/items/{conv_id}/stop", response_model=ExtItemOut, dependencies=SIGNED_IN)
def stop(conv_id: int, db: Session = DB) -> dict[str, Any]:
    conv = _get(db, conv_id)
    if conv.kind == bs_svc.KIND:
        bs_svc.stop(db, conv.id)
    else:
        conv_svc.stop(db, conv.id)
    return _item(db, conv)


@public.post("/items/{conv_id}/summarize", response_model=ExtItemOut, dependencies=SIGNED_IN)
def summarize(conv_id: int, db: Session = DB) -> dict[str, Any]:
    conv = _get(db, conv_id, "brainstorm")
    return _item(db, bs_svc.summarize_now(db, conv.id))


def _discard(db: Session, conv: Conversation, discarded: bool) -> dict[str, Any]:
    """ADR-234: the owner decided it is not worth doing. Only put away, with the chat it came from: it stays on the
    platform's 头脑风暴 page and can be taken back."""
    if discarded and (conv.options or {}).get("project_made"):
        raise DomainError("已经建成项目了，不能丢弃。", code="project_made")
    chats = db.scalars(select(Conversation).where(
        Conversation.options.contains({"source": SOURCE, "discussion_id": conv.id})))
    for c in [conv, *chats]:
        c.options = {**{k: v for k, v in (c.options or {}).items() if k != "discarded"},
                     **({"discarded": True} if discarded else {})}
    db.flush()
    return _item(db, conv)


@public.post("/items/{conv_id}/discard", response_model=ExtItemOut, dependencies=SIGNED_IN)
def discard(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return _discard(db, _get(db, conv_id, "brainstorm"), True)


@public.delete("/items/{conv_id}/discard", response_model=ExtItemOut, dependencies=SIGNED_IN)
def take_back(conv_id: int, db: Session = DB) -> dict[str, Any]:
    return _discard(db, _get(db, conv_id, "brainstorm"), False)


def _talk(db: Session, conv: Conversation) -> dict[str, Any]:
    """A chat so far, as something the discussion reads (data, like a page: not the owner's order)."""
    lines = []
    for m in db.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.status == "done",
            ConversationMessage.author.in_(("owner", "agent"))).order_by(ConversationMessage.id)):
        who = "主人" if m.author == "owner" else conv_svc._name(db, m.agent_id)
        lines.append(f"[{who}] {m.text}")
    return {"url": "", "title": f"讨论前的问答（对话 #{conv.id}）", "selection": "",
            "text": webpages.clean("\n\n".join(lines), webpages.DISCUSSION_TEXT), "cut": False}


@public.post("/brainstorms", response_model=ExtItemOut, status_code=201, dependencies=SIGNED_IN)
def discuss(body: ExtDiscussIn, db: Session = DB) -> dict[str, Any]:
    pages = _pages(body)
    videos.keep(db, pages)
    text = body.text.strip()
    chat = _get(db, body.from_id, "chat") if body.from_id is not None else None
    if chat is not None:
        db.refresh(chat, with_for_update=True)
        earlier = [{k: v for k, v in p.items() if k != "id"} for p in webpages.of(db, chat.id)]
        before = {p["url"]: p for p in earlier}
        pages = [webpages.merge(before.get(p["url"]), p) for p in pages]
        mine = {p["url"] for p in pages}
        # the chat goes last: an agent reads the newest MAX_PAGES
        pages = [*[p for p in earlier if p["url"] not in mine], *pages][-(webpages.MAX_PAGES - 1):] + [_talk(db, chat)]
        text = text or chat.title
    if not text and pages:
        text = f"从这个网页里能得到什么启发，值得做成什么？\n《{pages[0]['title']}》"
    text = _words(body, text)
    conv = bs_svc.start(db, topic=text, mode=body.mode, rounds=body.rounds, pages=pages)
    conv.options = {**(conv.options or {}), "source": SOURCE}
    if chat is not None:
        chat.options = {**(chat.options or {}), "discussion_id": conv.id}
    return _asked(db, conv, body.lang, body.speed)


@public.post("/items/{conv_id}/to-project", response_model=ExtProjectOut, status_code=201, dependencies=SIGNED_IN)
def to_project(conv_id: int, body: ExtProjectIn, db: Session = DB) -> dict[str, Any]:
    from app.api.brainstorm import make_project

    return make_project(db, _get(db, conv_id, "brainstorm"), name=body.name, wish=body.wish, start=body.start)


@public.post("/items/{conv_id}/to-idea", response_model=ExtIdeaOut, status_code=201, dependencies=SIGNED_IN)
def to_idea(conv_id: int, db: Session = DB) -> dict[str, Any]:
    conv = _get(db, conv_id, "brainstorm")
    idea = bs_svc.to_idea(db, conv.id, actor=current_actor.get())
    return {"idea_id": idea["id"], "title": idea["title"]}
