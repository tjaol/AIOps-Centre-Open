"""ADR-226: one search box (Ctrl+K) over tasks, conversations, brainstorms, projects, videos and machines.

Every word must appear (any order, case ignored). "#12" or "12" finds task 12 first. A conversation is also found
by what was said in it; the hit then carries the line around the words.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session

from app.models import Conversation, ConversationMessage, Machine, Project, Task, VideoNote

PER_KIND = 6
SNIPPET = 90


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _all(words: list[str], *columns: Any) -> ColumnElement[bool]:
    return and_(*(or_(*(c.ilike(_like(w), escape="\\") for c in columns)) for w in words))


def snippet(text: str, words: list[str]) -> str:
    """The text around the first word found, on one line."""
    flat = " ".join(text.split())
    at = min((i for w in words if (i := flat.lower().find(w.lower())) >= 0), default=0)
    start = max(0, at - 25)
    cut = flat[start:start + SNIPPET]
    return ("…" if start else "") + cut + ("…" if start + SNIPPET < len(flat) else "")


def _tasks(db: Session, words: list[str], names: dict[int, str]) -> list[dict[str, Any]]:
    number = words[0].lstrip("#") if len(words) == 1 else ""
    exact = db.get(Task, int(number)) if number.isascii() and number.isdigit() and len(number) < 10 else None
    rows = list(db.scalars(select(Task).where(_all(words, Task.title)).order_by(Task.id.desc()).limit(PER_KIND)))
    if len(rows) < PER_KIND:
        seen = {t.id for t in rows}
        rows += [t for t in db.scalars(select(Task).where(_all(words, Task.title, Task.description))
                                       .order_by(Task.id.desc()).limit(PER_KIND * 2)) if t.id not in seen]
    if exact is not None:
        rows = [exact, *(t for t in rows if t.id != exact.id)]
    return [{"kind": "task", "id": t.id, "title": f"#{t.id} {t.title}", "detail": names.get(t.project_id, ""),
             "state": t.state, "url": f"/tasks/{t.id}"} for t in rows[:PER_KIND]]


def _conversations(db: Session, words: list[str]) -> list[dict[str, Any]]:
    shown = Conversation.kind != "terminal"
    by_title = list(db.scalars(select(Conversation).where(shown, _all(words, Conversation.title))
                               .order_by(Conversation.updated_at.desc()).limit(PER_KIND)))
    hits: dict[int, tuple[Conversation, str]] = {c.id: (c, "") for c in by_title}
    if len(hits) < PER_KIND:
        said = db.execute(select(Conversation, ConversationMessage.text)
                          .join(ConversationMessage, ConversationMessage.conversation_id == Conversation.id)
                          .where(shown, ConversationMessage.author.in_(("owner", "agent")),
                                 _all(words, ConversationMessage.text))
                          .order_by(ConversationMessage.id.desc()).limit(60)).all()
        for conv, text in said:
            if len(hits) >= PER_KIND:
                break
            hits.setdefault(conv.id, (conv, snippet(text, words)))
    return [{"kind": "brainstorm" if c.kind == "brainstorm" else "chat", "id": c.id, "title": c.title, "detail": line,
             "url": f"/brainstorm?id={c.id}" if c.kind == "brainstorm" else f"/answers/{c.id}"}
            for c, line in hits.values()]


def search(db: Session, query: str, *, admin: bool = True) -> list[dict[str, Any]]:
    words = query.split()[:8]
    if not words:
        return []
    names: dict[int, str] = {pid: name for pid, name in db.execute(select(Project.id, Project.name))}
    out = _tasks(db, words, names)
    out += _conversations(db, words)
    out += [{"kind": "project", "id": p.id, "title": p.name, "detail": "", "url": f"/board?project={p.id}"}
            for p in db.scalars(select(Project).where(_all(words, Project.name)).order_by(Project.id).limit(PER_KIND))]
    out += [{"kind": "video", "id": v.id, "title": v.title or v.url, "detail": v.uploader, "url": f"/videos?id={v.id}"}
            for v in db.scalars(select(VideoNote).where(_all(words, VideoNote.title, VideoNote.url))
                                .order_by(VideoNote.id.desc()).limit(PER_KIND))]
    if admin:   # the machines page is the admin's only (ADR-201)
        out += [{"kind": "machine", "id": m.id, "title": m.name, "detail": m.os, "url": "/machines"}
                for m in db.scalars(select(Machine).where(_all(words, Machine.name)).limit(PER_KIND))]
    return out
