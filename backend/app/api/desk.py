"""What the whole panel shares: what waits for the owner (ADR-225) and the search box (ADR-226)."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.services import decisions, finder

router = APIRouter(tags=["desk"])


class WaitingOut(BaseModel):
    key: str
    kind: str                       # chat / terminal / align / relay (ADR-265, 267: a card in the chat)
    title: str
    url: str
    message_id: int
    conversation_id: int | None = None
    terminal_id: int | None = None
    agent_id: str | None = None
    ask: dict[str, Any] | None = None   # chat: the same card the conversation shows
    command: str = ""                   # terminal
    reason: str = ""
    since: datetime
    until: datetime | None = None       # refused by itself then; align: goes on with the recommended answers


class HitOut(BaseModel):
    kind: str                       # task / chat / brainstorm / project / video / machine
    id: int
    title: str
    detail: str
    url: str
    state: str = ""


def _admin(request: Request) -> bool:
    return getattr(request.state, "role", "admin") == "admin"


@router.get("/waiting", response_model=list[WaitingOut])
def waiting(request: Request, db: Session = DB) -> list[dict[str, Any]]:
    """ADR-225: agents stopped until the owner says yes or no, besides the task approvals (GET /approvals)."""
    return [w for w in decisions.waiting(db) if w["kind"] != "terminal" or _admin(request)]


@router.get("/search", response_model=list[HitOut])
def search(request: Request, q: str = Query(default="", max_length=200), db: Session = DB) -> list[dict[str, Any]]:
    """ADR-226: tasks, conversations (also by what was said), brainstorms, projects, videos, machines."""
    return finder.search(db, q, admin=_admin(request))
