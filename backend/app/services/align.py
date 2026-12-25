"""先对齐，再开工 (ADR-265): before a bigger or unclear piece of work starts, the owner sees what the agent is about to
make and answers at most three questions, once.

* A task: ``tasks.start_task`` asks ``hold``. Rules decide without a model whether it is worth a look (a small, clear
  task starts at once, and so does everything the platform made itself). Then an `align` job lets the developer look
  at the code and draw a sketch or write a sample; it may also find that nothing needs asking.
* A chat that works in its own worktree: the chat agent ends its answer with an ``aiops-align`` block instead of
  starting (``from_reply``).

The card never holds the work up for long: after ``align_wait_minutes`` the recommended answers are taken and marked
as the platform's choice, unless a question is about something that cannot be undone. If the sketch cannot be made,
the work starts without one. What was confirmed (``agreed``) goes to the developer, the reviewer and the result card.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Conversation, ConversationMessage, Job, Task
from app.services import cards, runtime_settings
from app.services.errors import DomainError
from app.services.events import append_event

KEY = "align"
WAITING = ("drafting", "asking")
MAX_QUESTIONS = 3
DRAFT_GIVE_UP = timedelta(minutes=15)
# Work the platform made itself, or that is already written: nobody has to confirm it.
_NOT_KINDS = ("self_repair", "ci_fix")
_NOT_MARKS = ("chat_commit", "parent_goal_id", "incubator_loop", "incubator_graduation", "incubator_graduate_of",
              "incubator_idea", "fixes_task")

_BLOCK = re.compile(r"```aiops-align\s*\n(.*?)\n?```\s*", re.S)


def on(session: Session) -> bool:
    return bool(runtime_settings.get(session, "align_first"))


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- tasks


def record(task: Task) -> dict[str, Any]:
    return dict((task.metadata_json or {}).get(KEY) or {})


def _save(task: Task, **changes: Any) -> dict[str, Any]:
    rec = {**record(task), **changes}
    task.metadata_json = {**(task.metadata_json or {}), KEY: rec}
    return rec


def wanted(session: Session, task: Task) -> bool:
    from app.services import rehearsal

    meta = task.metadata_json or {}
    if not on(session) or meta.get("kind") in _NOT_KINDS or any(meta.get(k) for k in _NOT_MARKS):
        return False
    size = rehearsal.size(task)
    if size == "large":
        return True
    # someone already wrote down what counts as done, in words that can be checked: that is the agreement
    return size != "small" and not rehearsal.clear_criteria(task)


def hold(session: Session, task: Task) -> bool:
    """True while the task waits for its card (it stays `ready`). Asked at every start; only the first one can begin
    the wait."""
    rec = record(task)
    if rec:
        return rec.get("state") in WAITING
    if not wanted(session, task):
        return False
    _draft(session, task, [])
    return True


def _draft(session: Session, task: Task, feedback: list[str]) -> None:
    from app.workers import queue

    n = int(record(task).get("round") or 0) + 1
    _save(task, state="drafting", round=n, feedback=feedback, at=_now().isoformat())
    append_event(session, task, "task.align_started", {"round": n})
    queue.enqueue(session, kind=KEY, task_id=task.id, dedupe_key=f"align:{task.id}:{n}", payload={"round": n})


def go(session: Session, task: Task, state: str, **changes: Any) -> None:
    """The wait is over: remember how, and start the task."""
    from app.services import tasks as task_svc

    _save(task, state=state, **changes)
    append_event(session, task, "task.align_finished", {"state": state})
    if task.state == "ready":
        try:
            with session.begin_nested():
                task_svc.start_task(session, task.id)
        except DomainError as exc:   # a dependency came up meanwhile, the project was frozen: 开始 says so again
            append_event(session, task, "task.align_start_refused", {"error": str(exc)})


def drafted(session: Session, task: Task, result: dict[str, Any], agent_id: str) -> None:
    """The agent looked at it: a card, or nothing to ask."""
    if record(task).get("state") != "drafting" or task.state != "ready":
        return
    if not result.get("needed"):
        go(session, task, "not_needed")
        return
    conv = cards.conversation_for(session, task)
    msg = ask(session, conv, result, agent_id=agent_id, task=task)
    _save(task, state="asking", message_id=msg.id)


# --------------------------------------------------------------------------- the card


def parse(value: Any) -> dict[str, Any]:
    """The agent's proposal, checked. Raises ValueError when there is nothing to show."""
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, dict):
        raise ValueError("not an object")
    questions = []
    for q in data.get("questions") or []:
        options = [str(o).strip()[:120] for o in q.get("options") or [] if str(o).strip()][:4] \
            if isinstance(q, dict) else []
        if not options or not str(q.get("question") or "").strip():
            continue
        best = q.get("recommended")
        questions.append({"q": str(q["question"]).strip()[:300], "options": options,
                          "recommended": best if isinstance(best, int) and 0 <= best < len(options) else 0,
                          "irreversible": bool(q.get("irreversible"))})
    out = {"needed": bool(data.get("needed", True)), "understanding": str(data.get("understanding") or "")[:1500],
           "sketch_html": str(data.get("sketch_html") or "")[:cards.MAX_VIEW_CHARS],
           "sample_markdown": str(data.get("sample_markdown") or "")[:cards.MAX_VIEW_CHARS],
           "not_doing": [str(x)[:200] for x in data.get("not_doing") or [] if str(x).strip()][:6],
           "questions": questions[:MAX_QUESTIONS]}
    if out["needed"] and not (out["understanding"] or out["sketch_html"] or out["sample_markdown"] or questions):
        raise ValueError("nothing to show")
    return out


def ask(session: Session, conv: Conversation, proposal: dict[str, Any], *, agent_id: str | None,
        task: Task | None = None) -> ConversationMessage:
    from app.services import notify

    view = (cards.save_view("sketch.html", proposal["sketch_html"]) if proposal["sketch_html"] else
            cards.save_view("sample.md", proposal["sample_markdown"]) if proposal["sample_markdown"] else None)
    minutes = int(runtime_settings.get(session, "align_wait_minutes"))
    keeps = minutes == 0 or any(q["irreversible"] for q in proposal["questions"])
    for old in cards.find(session, conv.id, KEY, task_id=task.id if task else None, states=("open", "redraft")):
        cards.update(session, old, {"state": "replaced"})
    card = {"type": KEY, "state": "open", "task_id": task.id if task else None,
            "agent_id": agent_id, "agent_name": cards.names(session, agent_id)[0],
            "understanding": proposal["understanding"], "view": view, "not_doing": proposal["not_doing"],
            "questions": proposal["questions"], "answers": [],
            "until": None if keeps else (_now() + timedelta(minutes=minutes)).isoformat()}
    msg = cards.post(session, conv, card, _words(card, "开工前确认，等回答"), task_id=task.id if task else None)
    first = proposal["questions"][0]["q"] if proposal["questions"] else proposal["understanding"]
    notify.collect_page(session, "开工前先看一眼：是不是你要的", f"{conv.title[:100]}\n{first[:200]}",
                        f"/answers/{conv.id}", "work.align")
    return msg


def _words(card: dict[str, Any], head: str) -> str:
    parts = [f"{head}。"]
    if card.get("understanding"):
        parts.append(f"要做的：{card['understanding']}")
    if card.get("not_doing"):
        parts.append("这次不做：" + "；".join(card["not_doing"]))
    given = {a["q"]: a for a in card.get("answers") or []}
    for q in card.get("questions") or []:
        a = given.get(q["q"])
        parts.append(f"问：{q['q']} " + (f"答：{a['a']}" + ("（平台按推荐替主人选的）" if a["by"] == "platform" else "")
                                        if a else f"（推荐：{q['options'][q['recommended']]}）"))
    if card.get("note"):
        parts.append(f"主人补充：{card['note']}")
    return "\n".join(parts)


def answer(session: Session, conv: Conversation, msg: ConversationMessage, action: str, *, text: str = "",
           answers: list[str]) -> None:
    card = cards.of(msg)
    if card.get("state") != "open":
        raise DomainError("这张卡片已经处理过了。", code="card_closed", status=409)
    text = text.strip()[:4000]
    if action == "go":
        _finish(session, conv, msg, "confirmed", answers, note=text)
    elif action == "skip":
        _finish(session, conv, msg, "skipped", [])
    elif action == "change":
        if not text:
            raise DomainError("说一句要改什么。", code="empty_message")
        cards.update(session, msg, {"state": "redraft", "note": text})
        task = _task(session, card)
        if task is not None:
            _draft(session, task, [*list(record(task).get("feedback") or []), text][-5:])
        else:
            from app.services import conversations as conv_svc

            conv.options = {**(conv.options or {}), "align_asked": False}   # the new sketch is confirmed again
            conv_svc.follow_up(session, conv.id, f"先别开工，草图改一下再给我看：{text}")
    else:
        raise DomainError(f"不认识的操作：{action}", code="bad_action")


def _task(session: Session, card: dict[str, Any]) -> Task | None:
    if not card.get("task_id"):
        return None
    return session.get(Task, int(card["task_id"]), with_for_update=True, populate_existing=True)


def _finish(session: Session, conv: Conversation, msg: ConversationMessage, state: str, given: list[str],
            note: str = "") -> None:
    """`given` holds the owner's answers in the order of the questions; an empty one is the recommended answer."""
    card = cards.of(msg)
    done = []
    for i, q in enumerate(card["questions"]):
        a = given[i].strip()[:500] if i < len(given) else ""
        done.append({"q": q["q"], "a": a or q["options"][q["recommended"]],
                     "by": "owner" if a or state == "confirmed" else "platform"})
    new = {**card, "state": state, "answers": done, "note": note, "until": None}
    head = {"confirmed": "开工前确认：看过了，就这样做", "skipped": "开工前确认：不用问，直接做",
            "auto": "开工前确认：没等到回答，按推荐的先做"}[state]
    cards.update(session, msg, new, _words(new, head))
    kept = {"understanding": card["understanding"], "not_doing": card["not_doing"], "view": card["view"],
            "answers": done, "note": note, "by": state}
    task = _task(session, card)
    if task is not None:
        go(session, task, state, agreed=kept)
        return
    from app.services import conversations as conv_svc
    from app.services import relay

    conv.options = {**(conv.options or {}), "agreed": kept}
    if not relay.after_align(session, conv):
        conv_svc._queue_reply(session, conv, "developer", "answer", purpose="follow_up")


def tick(session: Session) -> list[int]:
    """Every minute: cards nobody answered in time go on with the recommended answers; a sketch whose job is gone
    does not keep its task waiting."""
    done = []
    now = _now()
    rows = session.scalars(select(ConversationMessage).where(
        ConversationMessage.kind == cards.KIND, ConversationMessage.data["card"]["type"].astext == KEY,
        ConversationMessage.data["card"]["state"].astext == "open").with_for_update(skip_locked=True))
    for msg in list(rows):
        until = cards.of(msg).get("until")
        conv = session.get(Conversation, msg.conversation_id)
        if conv is not None and until and datetime.fromisoformat(str(until)) <= now:
            _finish(session, conv, msg, "auto", [])
            done.append(msg.id)
    for task in session.scalars(select(Task).where(Task.state == "ready",
                                                   Task.metadata_json[KEY]["state"].astext == "drafting")):
        at = record(task).get("at")
        live = session.scalar(select(Job.id).where(Job.task_id == task.id, Job.kind == KEY,
                                                   Job.status.in_(("queued", "running"))).limit(1))
        if live is None and at and now - datetime.fromisoformat(str(at)) > DRAFT_GIVE_UP:
            go(session, task, "no_sketch")
            done.append(task.id)
    return done


# --------------------------------------------------------------------------- what was agreed, for the agents


def agreed(task: Task) -> dict[str, Any] | None:
    return record(task).get("agreed")


def prompt_lines(kept: dict[str, Any] | None) -> dict[str, Any] | None:
    """For the prompts: the confirmed wording, the answers and the text of the sketch or sample itself."""
    if not kept:
        return None
    from app.services import chat_files

    view, text = kept.get("view") or {}, ""
    if view.get("type") in ("html", "markdown"):
        try:
            path, _ = chat_files.path(str(view["token"]))
            text = path.read_text(encoding="utf-8", errors="replace")[:20_000]
        except (DomainError, OSError):
            text = ""
    return {**{k: kept.get(k) for k in ("understanding", "not_doing", "answers", "note", "by")},
            "view_type": view.get("type"), "view": text}


# --------------------------------------------------------------------------- the chat agent's own card


def may_ask_in_chat(session: Session, conv: Conversation) -> bool:
    """Once per conversation, and only while nothing has been confirmed yet."""
    opts = conv.options or {}
    return on(session) and not opts.get("align_asked") and not opts.get("agreed") and not opts.get("cards_only")


def from_reply(text: str) -> tuple[str, dict[str, Any] | None]:
    """(the answer without its aiops-align block, the proposal in it)."""
    found = _BLOCK.search(text or "")
    if not found:
        return text, None
    rest = (text[:found.start()] + text[found.end():]).strip()
    try:
        return rest, parse(found.group(1))
    except (ValueError, TypeError, AttributeError):
        return rest or text, None
