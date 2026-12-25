"""ADR-225: everything an agent has stopped for until the owner decides, in one list.

The approval inbox only knew task approvals. A chat agent asking 允许 / 拒绝 (ADR-224) showed its card inside that
one conversation, and a terminal command waiting for a yes (ADR-201) only in that terminal, so with another page
open nobody saw them and the chat step was refused by itself after the approval time. This lists those two; the
task approvals keep their own endpoint (GET /approvals?status=pending) and the page shows both together.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Conversation, ConversationMessage, TerminalSession
from app.services import cards


def _chat_asks(db: Session, now: datetime) -> list[dict[str, Any]]:
    rows = db.execute(
        select(ConversationMessage, Conversation)
        .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
        .where(ConversationMessage.status == "running",
               ConversationMessage.data["live"]["ask"]["request_id"].astext != "")
        .order_by(ConversationMessage.id)).all()
    out = []
    for msg, conv in rows:
        data = msg.data or {}
        ask = data["live"]["ask"]
        if ask["request_id"] in (data.get("answers") or {}) or data.get("stop"):
            continue   # answered; the worker picks it up within a second
        until = ask.get("until")
        if until and datetime.fromisoformat(str(until)) <= now:
            continue   # refused by itself (or its worker is gone)
        out.append({"key": f"chat-{msg.id}-{ask['request_id']}", "kind": "chat", "title": conv.title,
                    "conversation_id": conv.id, "message_id": msg.id, "ask": ask, "until": until,
                    "agent_id": msg.agent_id, "since": msg.updated_at, "url": f"/answers/{conv.id}"})
    return out


def _terminal_steps(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(
        select(ConversationMessage, TerminalSession)
        .join(TerminalSession, TerminalSession.conversation_id == ConversationMessage.conversation_id)
        .where(TerminalSession.status == "open", ConversationMessage.role == "operator",
               ConversationMessage.data["confirm"].astext == "pending")
        .order_by(ConversationMessage.id)).all()
    out = []
    for msg, term in rows:
        data = msg.data or {}
        if data.get("handled") or msg.status == "skipped" or (term.agent or {}).get("state") != "running":
            continue
        out.append({"key": f"terminal-{msg.id}", "kind": "terminal", "title": term.machine_name,
                    "terminal_id": term.id, "message_id": msg.id, "command": str(data.get("command") or "")[:4000],
                    "reason": str(data.get("danger") or ""), "agent_id": msg.agent_id, "since": msg.updated_at,
                    "url": f"/terminals/{term.id}"})
    return out


def waiting(db: Session, now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now(UTC)
    return [*_chat_asks(db, now), *_terminal_steps(db), *cards.waiting(db, now)]
