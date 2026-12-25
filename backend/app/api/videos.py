"""视频 (ADR-209): video links the agents understand, and what to do with one."""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi import Path as PathParam
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.models import Project
from app.services import kickoff, localcopy, runtime_settings, video_fetch
from app.services import videos as svc
from app.services.audit import audit
from app.services.errors import Invalid, NotFound

router = APIRouter(prefix="/videos", tags=["videos"])
public = APIRouter(tags=["videos"])

SETTING_KEYS = ("video_enabled", "video_transcribe", "video_whisper_model", "video_max_minutes", "video_proxy",
                "video_frames", "video_vision_machine", "video_vision_model", "video_vision_mac_model",
                "video_gen_prompt", "video_quick_summary")
MAX_COOKIE_BYTES = 1_000_000


class VideoIn(BaseModel):
    url: str = Field(min_length=8, max_length=4000)


class LookupIn(BaseModel):
    text: str = Field(default="", max_length=40000)


class VideoOut(BaseModel):
    id: int
    url: str
    site: str
    site_name: str
    title: str
    uploader: str
    duration_seconds: int
    status: str
    stage: str
    source: str
    source_name: str
    language: str
    gist: str
    summary: str
    error: str
    note: str
    thumbnail: str
    transcript_chars: int
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    usage: dict[str, Any] = Field(default_factory=dict)
    frames: list[dict[str, Any]] = Field(default_factory=list)
    frames_error: str = ""
    vision: dict[str, Any] | None = None
    vision_error: str = ""
    gen_prompt: str = ""
    summary_level: str = ""            # ADR-236: quick (from the words, the picture still being looked at) / full
    times: dict[str, int] = Field(default_factory=dict)   # seconds from the start when each step finished


class VideoDetailOut(VideoOut):
    transcript: str
    description: str
    chapters: list[dict[str, Any]]


class LinkOut(BaseModel):
    url: str
    site: str
    site_name: str
    video: VideoOut | None


class ToProjectIn(BaseModel):
    wish: str = Field(default="", max_length=4000)
    start: bool = True


class AttachIn(BaseModel):
    project_id: int


class ToIdeaIn(BaseModel):
    title: str = Field(default="", max_length=200)


class CookiesIn(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_COOKIE_BYTES)


class VideoSettingsOut(BaseModel):
    settings: dict[str, Any]
    cookies_set: bool
    cookie_domains: list[str]
    whisper_models: list[str]
    vision_machines: list[dict[str, Any]] = Field(default_factory=list)
    vision_auto: str = ""



def _actor() -> str:
    from app.auth.token import current_actor

    return current_actor.get() or "admin"


def _ready(db: Session, video_id: int) -> Any:
    note = svc.get(db, video_id)
    if note.status not in svc.FINISHED:
        raise Invalid("视频还没读完，读完再用（页面上能看到进度）", code="video_not_ready")
    return note


@router.get("", response_model=list[VideoOut])
def list_videos(db: Session = DB) -> list[dict[str, Any]]:
    return [svc.note_out(n) for n in svc.recent(db)]


@router.post("", response_model=VideoOut, status_code=201)
def add_video(body: VideoIn, db: Session = DB) -> dict[str, Any]:
    if not svc.enabled(db):
        raise Invalid("视频理解在设置里关着（「视频」页 → 设置）", code="video_disabled")
    note = svc.add(db, body.url)
    if note.status == "failed":   # pasted again after it failed: try again
        note = svc.retry(db, note.id)
    return svc.note_out(note)


@router.post("/lookup", response_model=list[LinkOut])
def lookup(body: LookupIn, db: Session = DB) -> list[dict[str, Any]]:
    """The video links in a text and what the platform knows about each (creates nothing)."""
    return [{"url": url, "site": site, "site_name": svc.SITE_ZH.get(site, site),
             "video": svc.note_out(note) if note is not None else None}
            for url, site, note in svc.lookup(db, body.text)]


@router.get("/settings", response_model=VideoSettingsOut)
def get_settings_view(db: Session = DB) -> dict[str, Any]:
    path = video_fetch.cookie_path()
    domains: list[str] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 7 and not line.startswith("# "):
                d = parts[0].removeprefix("#HttpOnly_").lstrip(".")
                if d and d not in domains:
                    domains.append(d)
    return {"settings": {k: runtime_settings.get(db, k) for k in SETTING_KEYS}, "cookies_set": path.is_file(),
            "cookie_domains": domains[:30], "whisper_models": list(runtime_settings.WHISPER_MODELS),
            **_vision_choices(db)}


def _vision_choices(db: Session) -> dict[str, Any]:
    """Machines that can run the vision model (Linux over SSH), and the one 自动 picks now."""
    from sqlalchemy import select

    from app.models import Machine
    from app.services import video_vision

    rows = [m for m in db.scalars(select(Machine).order_by(Machine.id))
            if video_vision.is_mac(m) or video_vision.is_gpu_box(m)]
    picked = video_vision.machine(db)
    return {"vision_machines": [{"id": m.id, "name": m.name, "gpu": str((m.info or {}).get("gpu") or "")[:120],
                                 "kind": "mac" if video_vision.is_mac(m) else "gpu"} for m in rows],
            "vision_auto": picked.name if picked is not None else ""}


@router.put("/cookies", response_model=VideoSettingsOut)
def put_cookies(body: CookiesIn, db: Session = DB) -> dict[str, Any]:
    """cookies.txt (Netscape format, from a browser extension) for sites that want a login or fresh cookies."""
    text = body.text.replace("\r\n", "\n")
    rows = [ln for ln in text.splitlines() if ln.strip() and (not ln.startswith("#") or ln.startswith("#HttpOnly_"))]
    if not rows or not all(len(ln.split("\t")) >= 7 for ln in rows):
        raise Invalid("不是 cookies.txt 格式（Netscape 格式，每行 7 列用 Tab 分开）。用浏览器扩展「Get cookies.txt "
                      "LOCALLY」导出后整段粘贴。", code="invalid_cookies")
    if not text.startswith("# Netscape HTTP Cookie File") and not text.startswith("# HTTP Cookie File"):
        text = "# Netscape HTTP Cookie File\n" + text
    path = video_fetch.cookie_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    audit(db, action="video.cookies", target_type="setting", target_id=0, actor_id=_actor(), after={"rows": len(rows)})
    return get_settings_view(db)


@router.delete("/cookies", response_model=VideoSettingsOut)
def delete_cookies(db: Session = DB) -> dict[str, Any]:
    video_fetch.cookie_path().unlink(missing_ok=True)
    audit(db, action="video.cookies_removed", target_type="setting", target_id=0, actor_id=_actor())
    return get_settings_view(db)


@router.get("/{video_id}", response_model=VideoDetailOut)
def get_video(video_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.note_out(svc.get(db, video_id), full=True)


@router.post("/{video_id}/retry", response_model=VideoOut)
def retry(video_id: int, db: Session = DB) -> dict[str, Any]:
    return svc.note_out(svc.retry(db, video_id))


@router.post("/{video_id}/rewrite", response_model=VideoOut)
def rewrite(video_id: int, db: Session = DB) -> dict[str, Any]:
    """ADR-219: write the summary and the 生成提示词 again from what was already read (no new download)."""
    return svc.note_out(svc.rewrite(db, video_id))


@router.delete("/{video_id}", status_code=204)
def delete(video_id: int, db: Session = DB) -> Response:
    db.delete(svc.get(db, video_id))
    svc.drop_frames(video_id)
    return Response(status_code=204)


@router.get("/{video_id}/frames/{name}", response_class=Response,
            responses={200: {"content": {"image/jpeg": {}}}})
def frame(video_id: int, name: str) -> Response:
    """One keyframe (JPEG) of a video."""
    if not re.fullmatch(r"\d{2,3}_\d{4,6}\.jpg", name):
        raise NotFound("no such frame")
    path = svc.frames_dir(video_id) / name
    if not path.is_file():
        raise NotFound("no such frame")
    return Response(path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.post("/{video_id}/to-project", status_code=201)
def to_project(video_id: int, body: ToProjectIn, db: Session = DB) -> dict[str, Any]:
    """A new project from the video (快速开始): its handoff is the video's summary and the owner's wish; the
    transcript goes into the project folder as a kickoff document. A planner proposes the first tasks."""
    from app.api.projects import quick_start
    from app.schemas import QuickStartIn

    note = _ready(db, video_id)
    out = quick_start(QuickStartIn(filename="handoff.md", content=svc.handoff(note, body.wish), start=body.start), db)
    project = db.get(Project, out["project"].id)
    if project is not None:
        _write_material(project, note)
    audit(db, action="video.to_project", target_type="project", target_id=project.id if project else 0,
          actor_id=_actor(), after={"video_id": note.id})
    return {"project_id": project.id if project else None, "goal_task_id": out.get("goal_task_id"),
            "folder": out.get("folder")}


def _write_material(project: Project, note: Any) -> str:
    folder = localcopy.project_folder(project)
    if folder is None:
        raise Invalid("这个项目没有本地文件夹，视频资料放不进去：先在「项目」页给它选一个文件夹。", code="no_folder")
    dest = folder / "视频资料"
    dest.mkdir(parents=True, exist_ok=True)
    name = svc.doc_name(note)
    (dest / name).write_text(svc.material_doc(note), encoding="utf-8")
    kickoff.refresh(project.id, folder, force=True)
    return f"视频资料/{name}"


@router.post("/{video_id}/attach")
def attach(video_id: int, body: AttachIn, db: Session = DB) -> dict[str, Any]:
    """Put the video into an existing project's material: every agent run of the project reads it."""
    note = _ready(db, video_id)
    project = db.get(Project, body.project_id)
    if project is None:
        raise NotFound("project not found")
    path = _write_material(project, note)
    audit(db, action="video.attach", target_type="project", target_id=project.id, actor_id=_actor(),
          after={"video_id": note.id, "file": path})
    return {"project_id": project.id, "file": path}


@router.post("/{video_id}/to-idea", status_code=201)
def to_idea(video_id: int, body: ToIdeaIn, db: Session = DB) -> dict[str, Any]:
    from app.services import ideas

    note = _ready(db, video_id)
    problem = f"来自视频 {note.url}「{note.title}」\n\n{note.summary or note.gist}"
    idea = ideas.add_owner_idea(db, {"title": (body.title.strip() or note.title or "视频里的想法")[:200],
                                     "problem": problem[:2000], "category": "work"}, _actor())
    return {"idea_id": idea["id"], "title": idea["title"]}


@public.get("/video-job/{token}", response_class=Response, responses={200: {"content": {"application/x-tar": {}}}})
def video_job(request: Request, token: str = PathParam(min_length=20, max_length=64)) -> Response:
    """A video's keyframes and the vision scripts, for the machine that describes them (ADR-209). One-off: the
    token is random, works once and for 10 minutes; a wrong one counts as a failed login."""
    from app.auth import limits
    from app.services import video_vision

    if limits.locked_out(limits.client_ip(request)):
        raise Invalid("too many wrong codes; wait 10 minutes", code="locked_out")
    payload = video_vision.take(token)
    if payload is None:
        limits.record_auth_failure(limits.client_ip(request))
        raise NotFound("这个地址无效或已过期")
    return Response(payload, media_type="application/x-tar")
