"""中途能看，随时能改 (ADR-266): what the owner says while work runs reaches the agent at its next step, and the first
version that can be looked at is shown while the work goes on.

Words. In a conversation whose tasks are running, the owner's message is kept on each of them
(``metadata_json.owner_words``) instead of only being answered. A running agent that can take words in
(``adapter.say``) gets them after its current step; for one that cannot, or when the review is on, they start the next
round, so no word is lost and a change is never merged past one. A question is only answered, as before.

Pictures. The agent puts its first version into ``aiops-preview/`` of its worktree (never committed) and goes on; the
platform finds it there (``look``). At the end the same folder holds what the result looks like (``final``).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope
from app.models import Conversation, ConversationMessage, Task
from app.services import align, cards, runtime_settings
from app.services.errors import DomainError
from app.services.events import append_event

log = logging.getLogger(__name__)

WORDS = "owner_words"
FOLDER = "aiops-preview"
VIEW_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".html", ".md")
MAX_WORDS = 30
# States in which a word still changes this task's work. Waiting for an approval or merged: the chat agent answers.
TAKES_WORDS = ("ready", "queued", "running", "awaiting_tool_approval", "rework", "reviewing", "paused")

_ASKS = re.compile(r"[?？]\s*$|(吗|呢|么|没有)[。!！~\s]*$|^(为什么|为啥|怎么(?!改)|什么时候|多久|多少|几|哪|谁"
                   r"|what|why|how|when|where|who|is |are |do |does |did |can )"
                   r"|(到哪了|进度|做得怎么样|还要多久|什么情况)", re.I)
_NODS = re.compile(r"^(好+的?|行|可以|嗯+|哦+|收到|谢谢|辛苦了?|没问题|继续|对的?|是的?|ok(ay)?|yes|thanks?|thank you"
                   r"|go on|👍)[啊呀吧了的。.!！~\s]*$", re.I)


def is_change(text: str) -> bool:
    """Words that change the work, told apart from a question or a nod without asking a model."""
    text = text.strip()
    return bool(text) and not _NODS.match(text) and not _ASKS.search(text)


# --------------------------------------------------------------------------- words for tasks


def pending(task: Task) -> list[dict[str, Any]]:
    return [w for w in (task.metadata_json or {}).get(WORDS) or [] if w.get("state") == "new"]


def texts(task: Task) -> list[str]:
    return [str(w["text"]) for w in (task.metadata_json or {}).get(WORDS) or [] if w.get("state") != "withdrawn"]


def _locked(session: Session, task_id: int) -> Task | None:
    return session.get(Task, task_id, with_for_update=True, populate_existing=True)


def _set(session: Session, task: Task, ids: set[int], state: str, run_id: int | None = None,
         only: tuple[str, ...] = ("new",)) -> list[int]:
    """Move words on, and the owner's cards with them."""
    moved, words = [], []
    for w in (task.metadata_json or {}).get(WORDS) or []:
        if w["id"] in ids and w["state"] in only:
            w = {**w, "state": state, **({"run_id": run_id} if run_id else {})}
            moved.append(int(w["id"]))
        words.append(w)
    if not moved:
        return []
    task.metadata_json = {**task.metadata_json, WORDS: words}
    for msg in session.scalars(select(ConversationMessage).where(ConversationMessage.id.in_(moved)).with_for_update()):
        card = cards.of(msg)
        items = [{**i, "state": state} if i["task_id"] == task.id else i for i in card.get("items") or []]
        cards.update(session, msg, {"items": items, "state": _overall(items)})
    return moved


def _overall(items: list[dict[str, Any]]) -> str:
    states = {i["state"] for i in items}
    for s in ("new", "sent", "done"):
        if s in states:
            return "waiting" if s == "new" else s
    return "withdrawn"


def take(session: Session, conv: Conversation, text: str, files: list[dict[str, Any]] | None = None) -> bool:
    """The owner wrote in a conversation with work under way. True when the words went to the work."""
    if not is_change(text):
        return False
    from app.services.conversations import linked_tasks

    tasks = [t for t in linked_tasks(session, conv.id) if t.state in TAKES_WORDS and not _is_goal(t)
             and (t.state != "ready" or align.record(t).get("state") in align.WAITING)
             # delivered from the chat's own worktree (ADR-224): what comes next is written there, not in the task
             and not (t.metadata_json or {}).get("chat_commit")]
    named = {int(n) for n in re.findall(r"#(\d+)", text)}
    tasks = [t for t in tasks if t.id in named] or ([] if named else tasks)
    if not tasks:
        return False
    from app.services.assignment import current_agents

    items: list[dict[str, Any]] = [{"task_id": t.id, "title": t.title[:100], "state": "new",
              "agent_name": cards.names(session, current_agents(session, t.id).get("developer"))[0]} for t in tasks]
    who = "、".join(dict.fromkeys(str(i["agent_name"]) for i in items))
    later = all(t.state in ("ready", "queued", "paused") for t in tasks)
    msg = cards.post(session, conv, {"type": "words", "state": "waiting", "text": text[:2000], "items": items},
                     f"收到，传给 {who}，"
                     + ("它一开始做就会看到。" if later else "它做完手上这一步就改，任务没有停。"))
    for t in tasks:
        task = _locked(session, t.id)
        assert task is not None
        word = {"id": msg.id, "text": _with_files(text[:4000], files or []), "files": files or [], "state": "new",
                "at": datetime.now(UTC).isoformat(timespec="seconds")}
        task.metadata_json = {**task.metadata_json,
                              WORDS: [*(task.metadata_json.get(WORDS) or []), word][-MAX_WORDS:]}
        append_event(session, task, "task.owner_words", {"text": text[:500], "message_id": msg.id})
    return True


def _with_files(text: str, files: list[dict[str, Any]]) -> str:
    from app.services.chat_files import in_workspace

    return text + (" [files, open with the Read tool: " + ", ".join(in_workspace(f) for f in files) + "]"
                   if files else "")


def place(words: list[dict[str, Any]], workspace: str) -> None:
    """The pictures that came with the words, into the agent's folder (never committed)."""
    from app.services import chat_files

    chat_files.place([f for w in words for f in w.get("files") or []], Path(workspace))


def _is_goal(task: Task) -> bool:
    return (task.metadata_json or {}).get("kind") == "goal"


def for_run(task_id: int) -> list[dict[str, Any]]:
    with session_scope() as s:
        task = s.get(Task, task_id)
        return pending(task) if task is not None else []


def reached(session: Session, task_id: int, ids: list[int], run_id: int) -> None:
    """The running agent has read them."""
    task = _locked(session, task_id)
    if task is not None and _set(session, task, set(ids), "sent", run_id):
        append_event(session, task, "task.owner_words_read", {"count": len(ids)}, run_id=run_id)


def run_starts(session: Session, task: Task, run_id: int) -> None:
    """A development run begins with every word so far in its prompt."""
    ids = {int(w["id"]) for w in (task.metadata_json or {}).get(WORDS) or []}
    _set(session, task, ids, "sent", run_id, only=("new", "sent"))   # sent: to a run that did not get to its end


def run_done(session: Session, task: Task, run_id: int) -> None:
    ids = {int(w["id"]) for w in (task.metadata_json or {}).get(WORDS) or [] if w.get("run_id") == run_id}
    _set(session, task, ids, "done", only=("sent",))


def another_round(session: Session, task: Task, *, after: str, cycle: int) -> bool:
    """Words the last run never saw: the developer does another round with them before anything goes further.
    Called where a development run ended (task `running`) and where the review passed (`reviewing`)."""
    from app.services.task_state import transition
    from app.workers import queue

    left = pending(task)
    if not left or task.state not in ("running", "reviewing"):
        return False
    findings = [{"severity": "major", "file": "", "line": None, "summary": f"主人中途说：{w['text']}",
                 "suggestion": str(w["text"])} for w in left]
    if task.state == "reviewing":
        cycle += 1
        task.max_review_cycles = max(task.max_review_cycles, cycle)
    transition(session, task, "queued" if task.state == "running" else "rework", reason="按中途说的话再改一轮")
    queue.enqueue(session, kind="develop", task_id=task.id, dedupe_key=f"develop:{task.id}:words:{after}",
                  payload={"cycle": cycle, "human_feedback": findings})
    return True


# --------------------------------------------------------------------------- words for a chat at work


def chat_words(msg_id: int) -> list[dict[str, Any]]:
    """What the owner wrote in the conversation after the answer `msg_id` began. A message with web pages waits for
    the next answer: they are read there."""
    with session_scope() as s:
        msg = s.get(ConversationMessage, msg_id)
        if msg is None:
            return []
        rows = s.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == msg.conversation_id, ConversationMessage.author == "owner",
            ConversationMessage.id > msg_id).order_by(ConversationMessage.id))
        return [{"id": m.id, "text": _with_files(m.text[:4000], (m.data or {}).get("attachments") or []),
                 "files": (m.data or {}).get("attachments") or []} for m in rows
                if not (m.data or {}).get("steered") and not (m.data or {}).get("pages")]


def chat_reached(msg_id: int, ids: list[int]) -> None:
    """The chat agent read them while working: the answer that waited for them is not needed any more."""
    with session_scope() as s:
        for m in s.scalars(select(ConversationMessage).where(ConversationMessage.id.in_(ids)).with_for_update()):
            m.data = {**(m.data or {}), "steered": msg_id}
    if chat_words(msg_id):
        return
    with session_scope() as s:
        msg = s.get(ConversationMessage, msg_id)
        if msg is None:
            return
        left = s.scalar(select(ConversationMessage.id).where(
            ConversationMessage.conversation_id == msg.conversation_id, ConversationMessage.author == "owner",
            ConversationMessage.id > msg_id, ~ConversationMessage.data.has_key("steered")).limit(1))
        if left is not None:   # one with web pages still waits for its answer
            return
        for waiting in s.scalars(select(ConversationMessage).where(
                ConversationMessage.conversation_id == msg.conversation_id, ConversationMessage.id > msg_id,
                ConversationMessage.author == "agent", ConversationMessage.role == "developer",
                ConversationMessage.status == "pending",
                ConversationMessage.data["purpose"].astext == "follow_up").with_for_update(skip_locked=True)):
            s.delete(waiting)


# --------------------------------------------------------------------------- pictures


def previews_on(session: Session) -> bool:
    return bool(runtime_settings.get(session, "midway_preview"))


def _read(folder: Path, stem: str) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    """(the note, the stored picture) of ``first`` / ``final``. Links are not followed: the agent's folder must not
    become a way to read other files of the worker."""
    note_file = folder / f"{stem}.json"
    try:
        if folder.is_symlink() or note_file.is_symlink() or note_file.stat().st_size > 50_000:
            return None
        note = json.loads(note_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None   # not there yet, or still being written
    if not isinstance(note, dict):
        return None
    for suffix in VIEW_SUFFIXES:
        f = folder / f"{stem}{suffix}"
        try:
            if f.is_file() and not f.is_symlink() and f.stat().st_size <= cards.MAX_IMAGE_BYTES:
                return note, cards.save_view(f.name, f.read_bytes())
        except OSError:
            continue
    return note, None


def _lines(note: dict[str, Any], key: str) -> list[str]:
    got = note.get(key)
    return [str(x)[:200] for x in (got if isinstance(got, list) else [got] if got else [])][:6]


def look(workspace: str, *, task_id: int | None = None, conv_id: int | None = None) -> bool:
    """Is there a first version to show? Posts its card once; True when there is nothing more to look for."""
    folder = Path(workspace) / FOLDER
    found = _read(folder, "first")
    if found is None:
        return False
    note, view = found
    if view is None:
        return False
    from app.services import notify

    with session_scope() as s:
        task = _locked(s, task_id) if task_id else None
        if task is not None:
            if (task.metadata_json or {}).get("preview_shown"):
                return True
            conv: Conversation | None = cards.conversation_for(s, task)
            task.metadata_json = {**task.metadata_json, "preview_shown": True}
        else:
            conv = s.get(Conversation, conv_id, with_for_update=True) if conv_id else None
            if conv is not None:
                if (conv.options or {}).get("preview_shown"):
                    return True
                conv.options = {**(conv.options or {}), "preview_shown": True}
        if conv is None:
            return True
        card: dict[str, Any] = {"type": "preview", "state": "open", "view": view, "ready": _lines(note, "ready"),
                "doing": _lines(note, "doing"), "differs": _lines(note, "differs"), "task_id": task_id}
        text = "第一版能看了，后面还在接着做。" + "".join(
            f"\n{head}：" + "；".join(card[key]) for head, key in (("已经有的", "ready"), ("还在做的", "doing"),
                                                                 ("和说好的不一样的", "differs")) if card[key])
        cards.post(s, conv, card, text, task_id=task_id)
        notify.collect_page(s, "第一版能看了", conv.title[:120], f"/answers/{conv.id}", "work.preview")
    return True


def final(workspace: str) -> dict[str, Any] | None:
    """What the finished work looks like, if the agent left a picture."""
    found = _read(Path(workspace) / FOLDER, "final")
    return found[1] if found else None


def clear_final(workspace: str) -> None:
    """A new round leaves its own picture of the result: an old one would show what is no longer there."""
    folder = Path(workspace) / FOLDER
    if folder.is_dir() and not folder.is_symlink():
        for f in folder.glob("final.*"):
            f.unlink(missing_ok=True)


# --------------------------------------------------------------------------- the owner's click


def answer(session: Session, conv: Conversation, msg: ConversationMessage, action: str, text: str) -> None:
    card = cards.of(msg)
    if card.get("type") == "words":
        _withdraw(session, conv, msg, action)
        return
    from app.services import conversations as conv_svc
    from app.services import relay
    from app.services import tasks as task_svc

    text = text.strip()
    task = session.get(Task, int(card["task_id"])) if card.get("task_id") else None
    if action == "ok" and card.get("state") == "open":
        cards.update(session, msg, {"state": "ok"})
    elif action == "stop" and card.get("state") == "open":
        if task is not None:
            if task.state in ("completed", "cancelled", "awaiting_approval"):
                raise DomainError("它已经做完了，直接在对话里说要改什么。", code="too_late", status=409)
            task_svc.pause_task(session, task.id)
        elif not relay.stop(session, conv):
            conv_svc.stop(session, conv.id)
        cards.update(session, msg, {"state": "stopped"})
    elif action == "fix" and card.get("state") in ("open", "stopped"):
        if not text:
            raise DomainError("说一句哪里不对。", code="empty_message")
        cards.update(session, msg, {"state": "fixing", "said": text[:2000]})
        if task is None:
            conv_svc.follow_up(session, conv.id, text)
            return
        session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text, data={}))
        session.flush()
        if not take(session, conv, f"#{task.id} {text}"):
            task_svc.add_condition(task, text)
        if task.state == "paused":
            task_svc.resume_task(session, task.id)
    else:
        raise DomainError("这张卡片已经处理过了。", code="card_closed", status=409)


def _withdraw(session: Session, conv: Conversation, msg: ConversationMessage, action: str) -> None:
    """「这句不是给它的」: only while the agent has not read it; then it is answered like any other message."""
    from app.services import conversations as conv_svc

    if action != "separate":
        raise DomainError(f"不认识的操作：{action}", code="bad_action")
    got = False
    for item in cards.of(msg).get("items") or []:
        task = _locked(session, int(item["task_id"]))
        if task is not None and _set(session, task, {msg.id}, "withdrawn"):
            got = True
    if not got:
        raise DomainError("它已经读到这句话了，收不回来。再说一句纠正它就行。", code="too_late", status=409)
    conv_svc._queue_reply(session, conv, "developer", "answer", purpose="follow_up")
