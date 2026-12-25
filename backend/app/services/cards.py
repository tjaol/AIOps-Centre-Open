"""Cards an agent's work leaves in the conversation for the owner (ADR-265, 266, 267).

A card is a platform message of kind `card`; `data.card` is what the page draws, `text` says the same in words, for
the agents that read the conversation later and for clients that do not know the card. Types:

  align    开工前确认: a sketch or sample, what is left out, at most three questions (services/align.py)
  words    the owner's words said while the work runs, and how far they got (services/midway.py)
  preview  the first version that can be looked at, while the work goes on (services/midway.py)
  relay    one agent makes, another checks, and back (services/relay.py)
  result   做好了，看看是不是你要的 (below)

The owner's click is one endpoint: POST /conversations/{id}/cards/{message}. What waits for the owner (an open align
card, a relay that ran out of rounds) is also in GET /waiting.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Conversation, ConversationMessage, Task
from app.services.errors import DomainError, NotFound

KIND = "card"
MAX_VIEW_CHARS = 200_000
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def of(msg: ConversationMessage | None) -> dict[str, Any]:
    return dict((msg.data or {}).get("card") or {}) if msg is not None else {}


def post(session: Session, conv: Conversation, card: dict[str, Any], text: str, *,
         task_id: int | None = None) -> ConversationMessage:
    from app.services.conversations import _say

    return _say(session, conv, text, kind=KIND, task_id=task_id, data={"card": card})


def update(session: Session, msg: ConversationMessage, changes: dict[str, Any], text: str | None = None) -> None:
    msg.data = {**(msg.data or {}), "card": {**of(msg), **changes}}
    if text is not None:
        msg.text = text
    msg.updated_at = func.now()
    session.flush()


def find(session: Session, conv_id: int, kind: str, *, task_id: int | None = None,
         states: tuple[str, ...] = ()) -> list[ConversationMessage]:
    """The conversation's cards of one type, oldest first."""
    q = select(ConversationMessage).where(ConversationMessage.conversation_id == conv_id,
                                          ConversationMessage.kind == KIND,
                                          ConversationMessage.data["card"]["type"].astext == kind)
    if task_id is not None:
        q = q.where(ConversationMessage.task_id == task_id)
    if states:
        q = q.where(ConversationMessage.data["card"]["state"].astext.in_(states))
    return list(session.scalars(q.order_by(ConversationMessage.id)))


def conversation_for(session: Session, task: Task) -> Conversation:
    """The conversation a task's cards go to. A task that was not made in a conversation gets one of its own; no
    agent answers or concludes there by itself (`cards_only`)."""
    conv_id = (task.metadata_json or {}).get("conversation_id")
    conv = session.get(Conversation, int(conv_id)) if conv_id else None
    if conv is not None:
        return conv
    from app.services.assignment import current_agents

    who = current_agents(session, task.id)
    conv = Conversation(project_id=task.project_id, title=task.title[:300], kind="task",
                        developer_agent_id=who.get("developer"), reviewer_agent_id=who.get("reviewer"),
                        options={"cards_only": True})
    session.add(conv)
    session.flush()
    session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask",
                                    text=(task.description or task.title)[:20000], data={"task_ids": [task.id]}))
    session.flush()
    task.metadata_json = {**task.metadata_json, "conversation_id": conv.id}
    return conv


# --------------------------------------------------------------------------- pictures


def save_view(name: str, content: bytes | str) -> dict[str, Any] | None:
    """A sketch, sample or screenshot kept for a card: {"type": html | markdown | image, "token", "name"}. HTML is
    stored as plain text: opened by its address it can never run as a page of the platform; the cards show it in a
    frame that may not run scripts or load anything."""
    from app.services import chat_files

    suffix = Path(name).suffix.lower()
    if suffix in IMAGE_TYPES:
        data = content if isinstance(content, bytes) else content.encode()
        if not data or len(data) > MAX_IMAGE_BYTES:
            return None
        kind, mime = "image", IMAGE_TYPES[suffix]
    elif suffix in (".html", ".md"):
        text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
        if not text.strip():
            return None
        data = text[:MAX_VIEW_CHARS].encode()
        kind, mime = ("html" if suffix == ".html" else "markdown"), "text/plain; charset=utf-8"
    else:
        return None
    return {"type": kind, "token": chat_files.save(name, data, mime)["token"], "name": Path(name).name}


# --------------------------------------------------------------------------- 做好了 (the result card)


def names(session: Session, *ids: str | None) -> list[str]:
    from app.services.conversations import _name

    return [_name(session, i) for i in ids]


def post_result(session: Session, conv: Conversation, *, lines: list[str], view: dict[str, Any] | None,
                agreed: dict[str, Any] | None, task: Task | None = None, warn: str = "",
                delivered: bool = False) -> ConversationMessage:
    """The one card at the end, and one push. `lines` are facts from the platform's records."""
    from app.services import notify

    for old in find(session, conv.id, "result", states=("open",)):
        update(session, old, {"state": "replaced"})
    card = {"type": "result", "state": "open", "lines": lines, "view": view, "warn": warn,
            "agreed_view": (agreed or {}).get("view"), "task_id": task.id if task else None, "delivered": delivered}
    msg = post(session, conv, card, "做好了，看看是不是你要的。\n" + "\n".join(f"- {x}" for x in lines)
               + (f"\n注意：{warn}" if warn else ""), task_id=task.id if task else None)
    if task is not None:   # one push at the end, not two
        queued = session.info.get("aiops_notify", [])
        queued[:] = [m for m in queued if not (m.get("task_id") == task.id and m["event"] == "task.state_changed")]
    notify.collect_page(session, "做好了，看看是不是你要的", conv.title[:120], f"/answers/{conv.id}", "work.result")
    return msg


def task_result(session: Session, task: Task) -> None:
    """A task of the owner's is merged. Only when there is something to compare with: it was confirmed before it
    started, or the agent left a picture of the result."""
    from app.services import align

    meta = task.metadata_json or {}
    agreed, view = align.agreed(task), meta.get("result_view")
    if not (agreed or view) or not meta.get("conversation_id"):
        return
    from app.models import AgentRun, Review

    runs = session.scalar(select(func.count(AgentRun.id)).where(
        AgentRun.task_id == task.id, AgentRun.role == "developer", AgentRun.status == "succeeded")) or 0
    last = session.scalar(select(Review).where(Review.task_id == task.id).order_by(Review.id.desc()).limit(1))
    dev = session.scalar(select(AgentRun).where(AgentRun.task_id == task.id, AgentRun.role == "developer")
                         .order_by(AgentRun.id.desc()).limit(1))
    who = names(session, dev.agent_instance_id if dev else None, last.reviewer_agent_id if last else None)
    lines = [f"#{task.id} {task.title[:120]}：已合并"]
    if last is not None:
        lines.append(f"{who[0]} 做，{who[1]} 查，做了 {runs} 轮，最后一次审核通过")
    if dev is not None and dev.tests_passed is not None:
        lines.append("平台跑过测试：通过" if dev.tests_passed else "平台跑过测试：没通过")
    words = [w for w in meta.get("owner_words") or [] if w.get("state") != "withdrawn"]
    if words:
        lines.append(f"你中途说的 {len(words)} 句都给了 Agent")
    post_result(session, conversation_for(session, task), lines=lines, view=view, agreed=agreed, task=task,
                delivered=True)


def answer_result(session: Session, conv: Conversation, msg: ConversationMessage, action: str, text: str) -> None:
    from app.services import chat_work, relay
    from app.services import conversations as conv_svc

    card = of(msg)
    if card.get("state") != "open":
        raise DomainError("这张卡片已经处理过了。", code="card_closed", status=409)
    if action == "accept":
        update(session, msg, {"state": "accepted"})
        if not card.get("delivered") and chat_work.undelivered(conv):
            chat_work.deliver(session, conv.id, "")
        return
    if action not in ("almost", "no"):
        raise DomainError(f"不认识的操作：{action}", code="bad_action")
    text = text.strip()
    if not text:
        raise DomainError("说一句哪里不对，Agent 才知道改什么。", code="empty_message")
    update(session, msg, {"state": "fixing" if action == "almost" else "rejected", "said": text[:2000]})
    if card.get("task_id"):
        _fix_task(session, conv, int(card["task_id"]), action, text)
    elif (conv.options or {}).get("relay"):
        relay.again(session, conv, text, wrong=action == "no")
    else:
        conv_svc.follow_up(session, conv.id, text)


def _fix_task(session: Session, conv: Conversation, task_id: int, action: str, text: str) -> None:
    """The merged task is not what the owner wanted: a new task that starts from it, with everything agreed so far."""
    from app.services import conversations as conv_svc
    from app.services import tasks as task_svc
    from app.services.assignment import current_agents

    old = task_svc.get_task(session, task_id)
    how = "方向不对，主人要重新做" if action == "no" else "大体对了，差一点"
    who = current_agents(session, old.id)
    keep = {k: v for k, v in old.metadata_json.items() if k in ("align", "mock_scenario")}
    task = task_svc.create_task(session, {
        "project_id": old.project_id, "title": f"改一下：{text.splitlines()[0][:120]}",
        "description": f"任务 #{old.id}（{old.title}）已经合并，主人看过后说：{how}。\n\n主人的话：\n{text}\n\n"
                       f"原来的要求：\n{old.description or old.title}"[:20000],
        "acceptance_criteria": [text[:500]], "submit": True, "priority": old.priority,
        "metadata_json": {**keep, "source": "result_card", "conversation_id": conv.id, "fixes_task": old.id},
    })
    if who.get("developer") and who.get("reviewer"):
        try:
            with session.begin_nested():
                task_svc.assign(session, task.id, who["developer"], who["reviewer"])
        except DomainError:
            pass   # one of them is off now: the platform picks
    task_svc.start_task(session, task.id)
    conv_svc._say(session, conv, f"收到，已开始改（任务 #{task.id}），改好了再叫你。", task_id=task.id,
                  data={"task_ids": [task.id]})


# --------------------------------------------------------------------------- the owner's click


def answer(session: Session, conv_id: int, msg_id: int, action: str, *, text: str = "",
           answers: list[str] | None = None) -> Conversation:
    from app.services import align, midway, relay
    from app.services import conversations as conv_svc

    conv = conv_svc.get(session, conv_id)
    msg = session.get(ConversationMessage, msg_id, with_for_update=True, populate_existing=True)
    if msg is None or msg.conversation_id != conv.id or msg.kind != KIND:
        raise NotFound(f"card {msg_id} not found")
    kind = of(msg).get("type")
    if kind == "align":
        align.answer(session, conv, msg, action, text=text, answers=answers or [])
    elif kind in ("preview", "words"):
        midway.answer(session, conv, msg, action, text)
    elif kind == "relay":
        relay.answer(session, conv, msg, action, text)
    elif kind == "result":
        answer_result(session, conv, msg, action, text)
    else:
        raise DomainError("这张卡片没有可以按的。", code="bad_action")
    conv.updated_at = func.now()
    session.flush()
    return conv


def waiting(session: Session, now: datetime) -> list[dict[str, Any]]:
    """The cards something stands still for, as rows of GET /waiting."""
    rows = session.execute(
        select(ConversationMessage, Conversation)
        .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
        .where(ConversationMessage.kind == KIND,
               ((ConversationMessage.data["card"]["type"].astext == "align")
                & (ConversationMessage.data["card"]["state"].astext == "open"))
               | ((ConversationMessage.data["card"]["type"].astext == "relay")
                  & (ConversationMessage.data["card"]["state"].astext == "need_owner")))
        .order_by(ConversationMessage.id)).all()
    out = []
    for msg, conv in rows:
        card = of(msg)
        head = "开工前先看一眼" if card["type"] == "align" else str(card.get("note") or "接力停下了，等你决定")
        out.append({"key": f"card-{msg.id}", "kind": card["type"], "title": conv.title, "conversation_id": conv.id,
                    "message_id": msg.id, "reason": head, "until": card.get("until"),
                    "since": msg.created_at, "url": f"/answers/{conv.id}"})
    return out


def on_task_end(session: Session, task: Task, dst: str) -> None:
    """Nothing of an ended task goes on asking the owner."""
    conv_id = (task.metadata_json or {}).get("conversation_id")
    if not conv_id:
        return
    for kind, states in (("align", ("open",)), ("preview", ("open",)), ("words", ("waiting",))):
        for msg in find(session, int(conv_id), kind, task_id=task.id, states=states):
            update(session, msg, {"state": "closed"})
    if dst == "completed":
        task_result(session, task)
