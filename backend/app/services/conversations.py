"""The agents answer the owner's orders in words (ADR-138).

The owner types an order (or a question) on the command centre. Besides the tasks the order creates, a
conversation records it, and the developer agent answers it at once (what it understood, its plan, or the
answer to the question), then the reviewer agent adds its view. While the tasks run, the platform writes
short progress notes into the same conversation, and when every task is done the developer writes the
conclusion. The owner can ask follow-up questions in the conversation at any time.

Agent replies are rows with status `pending`; workers fill them in (workflows/chat.py), one at a time per
conversation, so the reviewer reads the developer's answer before it writes its own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.models import AgentInstance, Conversation, ConversationMessage, Task
from app.services.errors import DomainError, NotFound

MAX_ATTEMPTS = 2          # an answer that fails is tried once more (on another agent when there is one)
LEASE = timedelta(minutes=20)
HISTORY_MESSAGES = 24
FINISHED = ("completed", "cancelled", "failed")


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- agents


def _eligible(agent: AgentInstance, capability: str, project_id: int | None) -> bool:
    if not agent.enabled or capability not in (agent.capabilities or []) or agent.health == "unhealthy":
        return False
    return agent.allowed_projects is None or project_id is None or project_id in agent.allowed_projects


def pick_agent(session: Session, project_id: int | None, capability: str, *,
               exclude: set[str] | frozenset[str] = frozenset(),
               exclude_provider: str | None = None) -> AgentInstance | None:
    """The least busy enabled agent that can do `capability`; another provider than `exclude_provider` when
    one is free (cross-provider, like the review), real agents before the mock."""
    from app.services.assignment import active_run_count

    agents = [a for a in session.scalars(select(AgentInstance).order_by(AgentInstance.id))
              if _eligible(a, capability, project_id) and a.id not in exclude]
    if not agents:
        return None
    from app.services import quota
    from app.services.assignment import recently_limited

    limited = recently_limited(session, [a.id for a in agents])
    # ADR-220: an account that is out of (or almost out of) its plan quota answers only when nobody else can;
    # otherwise the one with more quota left goes first among equally busy ones.
    return min(agents, key=lambda a: (a.id in limited or bool(quota.low(session, a, capability)),
                                      exclude_provider is not None and a.provider_id == exclude_provider,
                                      a.adapter == "mock", active_run_count(session, a.id),
                                      -quota.bucket(session, a), a.id))


def _task_agents(session: Session, tasks: list[Task]) -> tuple[str | None, str | None]:
    from app.services.assignment import current_agents

    for t in tasks:
        cur = current_agents(session, t.id)
        if cur.get("developer") or cur.get("reviewer"):
            return cur.get("developer"), cur.get("reviewer")
    return None, None


def _queue_reply(session: Session, conv: Conversation, role: str, kind: str, *, task_id: int | None = None,
                 purpose: str = "first") -> ConversationMessage | None:
    agent_id = conv.developer_agent_id if role == "developer" else conv.reviewer_agent_id
    if not agent_id:
        return None
    msg = ConversationMessage(conversation_id=conv.id, author="agent", agent_id=agent_id, role=role, kind=kind,
                              status="pending", task_id=task_id, data={"purpose": purpose})
    session.add(msg)
    session.flush()
    from app.workers.queue import wake_workers

    wake_workers(session)
    return msg


def _say(session: Session, conv: Conversation, text: str, *, kind: str = "progress",
         task_id: int | None = None, data: dict[str, Any] | None = None) -> ConversationMessage:
    msg = ConversationMessage(conversation_id=conv.id, author="platform", kind=kind, text=text, task_id=task_id,
                              data=data or {})
    session.add(msg)
    conv.updated_at = func.now()
    session.flush()
    return msg


# --------------------------------------------------------------------------- owner actions


def linked_tasks(session: Session, conv_id: int) -> list[Task]:
    return list(session.scalars(select(Task).where(Task.metadata_json.contains({"conversation_id": conv_id}))
                                .order_by(Task.id)))


def create(session: Session, *, project_id: int | None, text: str, task_ids: list[int] | None = None,
           developer_agent_id: str | None = None, reviewer_agent_id: str | None = None,
           review: bool = False, attachments: list[str] | None = None, model: str = "",
           effort: str = "", mode: str = "", pages: list[dict[str, Any]] | None = None,
           relay: dict[str, Any] | None = None) -> Conversation:
    """A new order (with the tasks it created) or a question (no tasks): record it and ask the agents.

    ADR-222: one agent answers, like a chat window; the reviewer agent adds its view only when asked
    (`review`, or later with `ask_review`). The tasks themselves are still reviewed as before."""
    text = text.strip()
    files = _files(attachments)
    if not text and files:
        text = "（见附件）"
    if not text:
        raise DomainError("empty message", code="empty_message")
    tasks = [t for t in (session.get(Task, i) for i in task_ids or []) if t is not None]
    if project_id is None and tasks:
        project_id = tasks[0].project_id
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
    conv = Conversation(project_id=project_id, title=first_line[:300], kind="task" if tasks else "question")
    session.add(conv)
    session.flush()
    for t in tasks:
        t.metadata_json = {**t.metadata_json, "conversation_id": conv.id}
    dev, rev = _task_agents(session, tasks)
    dev = developer_agent_id or dev
    rev = reviewer_agent_id or rev
    dev_agent = session.get(AgentInstance, dev) if dev else None
    if dev_agent is None or not dev_agent.enabled:
        dev_agent = pick_agent(session, project_id, "develop")
    rev_agent = session.get(AgentInstance, rev) if rev else None
    if rev_agent is None or not rev_agent.enabled or (dev_agent and rev_agent.id == dev_agent.id):
        rev_agent = pick_agent(session, project_id, "review", exclude={dev_agent.id} if dev_agent else set(),
                               exclude_provider=dev_agent.provider_id if dev_agent else None)
    conv.developer_agent_id = dev_agent.id if dev_agent else None
    conv.reviewer_agent_id = rev_agent.id if rev_agent else None
    session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text,
                                    data={"task_ids": [t.id for t in tasks],
                                          **({"attachments": files} if files else {}),
                                          **({"pages": pages} if pages else {})}))   # ADR-231
    session.flush()
    if model or effort:   # ADR-223: picked under the input box before the first message
        change(session, conv.id, model=model, effort=effort)
    if mode and mode != "ask" and project_id:   # ADR-224
        change(session, conv.id, mode=mode)
    if tasks:
        _say(session, conv, "已建 " + "、".join(f"#{t.id}" for t in tasks) + " 并交给 Agent。"
             + ("开发 Agent 先说说它的理解和计划，审核 Agent 随后补充。" if review else "Agent 先说说它的理解和计划。"),
             data={"task_ids": [t.id for t in tasks]})
    if conv.developer_agent_id is None:
        _say(session, conv, "没有可用的 Agent 来回答（都停用了或不健康）。到 Agent 中心启用一个后再问。", kind="error")
        return conv
    if not tasks and _relay(session, conv, text, relay):
        return conv
    _queue_reply(session, conv, "developer", "answer")
    if review:
        _queue_reply(session, conv, "reviewer", "review", purpose="review")
    return conv


def _relay(session: Session, conv: Conversation, text: str, asked: dict[str, Any] | None) -> bool:
    """ADR-267: the owner arranged a relay, with the picker under the box or in words ("Claude 做完让 Codex 查")."""
    from app.services import relay

    if conv.kind not in ("question", "task") or relay.active(conv):
        return False
    plan = asked
    if plan is None and conv.project_id and not (conv.options or {}).get("speed"):
        plan = relay.parse(session, conv.project_id, text, conv.developer_agent_id)
    if plan is None:
        return False
    relay.begin(session, conv, maker=plan.get("maker"), checker=plan.get("checker"), merge=bool(plan.get("merge")))
    return True


def _files(tokens: list[str] | None) -> list[dict[str, Any]]:
    """ADR-223: the uploads a message carries."""
    if not tokens:
        return []
    from app.services import chat_files

    return chat_files.resolve(tokens)


def attachments(session: Session, conv_id: int) -> list[dict[str, Any]]:
    """Every upload of the conversation (placed in the chat's working directory before each answer)."""
    out: list[dict[str, Any]] = []
    for data in session.scalars(select(ConversationMessage.data).where(
            ConversationMessage.conversation_id == conv_id, ConversationMessage.author == "owner")):
        out += [a for a in (data or {}).get("attachments") or [] if isinstance(a, dict)]
    return out


def ask_review(session: Session, conv_id: int) -> Conversation:
    """ADR-222 (/审核): the reviewer agent (another provider) checks the conversation's latest answer."""
    conv = get(session, conv_id)
    if conv.reviewer_agent_id is None or conv.reviewer_agent_id == conv.developer_agent_id:
        dev = session.get(AgentInstance, conv.developer_agent_id) if conv.developer_agent_id else None
        rev = pick_agent(session, conv.project_id, "review", exclude={dev.id} if dev else set(),
                         exclude_provider=dev.provider_id if dev else None)
        conv.reviewer_agent_id = rev.id if rev else None
    if conv.reviewer_agent_id is None:
        raise DomainError("没有可用的审核 Agent（另一家的 Agent 都停用了或不健康）。", code="no_reviewer")
    conv.updated_at = func.now()
    _queue_reply(session, conv, "reviewer", "review", purpose="review")
    return conv


def change(session: Session, conv_id: int, *, developer_agent_id: str | None = None, project_id: int | None = None,
           title: str | None = None, model: str | None = None, effort: str | None = None,
           archived: bool | None = None, mode: str | None = None) -> Conversation:
    """ADR-222: /换 picks the agent that answers from now on (it starts its own session, with the history);
    /项目 moves the conversation to another project; the title can be renamed."""
    from app.models import Project

    conv = get(session, conv_id)
    if developer_agent_id is not None:
        agent = session.get(AgentInstance, developer_agent_id)
        if agent is None or not agent.enabled:
            raise DomainError(f"Agent {developer_agent_id} 不存在或没启用。", code="agent_unavailable")
        if conv.developer_agent_id != agent.id:   # ADR-223: the model / effort were the other agent's
            conv.options = {k: v for k, v in (conv.options or {}).items() if k not in ("chat_model", "chat_effort")}
        conv.developer_agent_id = agent.id
        if conv.reviewer_agent_id:
            rev = session.get(AgentInstance, conv.reviewer_agent_id)
            if rev is not None and rev.provider_id == agent.provider_id:
                conv.reviewer_agent_id = None   # /审核 picks one of another provider
    if project_id is not None:
        if session.get(Project, project_id) is None:
            raise NotFound(f"project {project_id} not found")
        if project_id != conv.project_id:
            conv.project_id = project_id
            # ADR-224: the old project's worktree is not this one's (a new one is made on the next answer)
            conv.options = {k: v for k, v in (conv.options or {}).items()
                            if k not in ("chat_session", "chat_base", "chat_delivered_sha", "chat_project")}
    if title is not None and title.strip():
        conv.title = title.strip()[:300]
    opts = dict(conv.options or {})
    if model is not None:   # ADR-223: the model and thinking effort under the input box, for this chat only
        opts["chat_model"] = model.strip()[:100]
    if effort is not None:
        from app.services import agent_models

        agent = session.get(AgentInstance, conv.developer_agent_id) if conv.developer_agent_id else None
        try:
            opts["chat_effort"] = agent_models.effort_value(agent.provider_id, effort) if agent and effort else ""
        except ValueError as exc:
            raise DomainError(str(exc), code="bad_effort") from exc
    if archived is not None:   # ADR-223: archived chats leave the list (the 已归档 view shows them)
        opts["archived"] = bool(archived)
    if mode is not None:   # ADR-224: 只问 / 计划 / 手动确认 / 自动改文件 / 全自动
        from app.adapters.prompts import CHAT_MODES

        if mode not in CHAT_MODES:
            raise DomainError(f"不认识的模式：{mode}", code="bad_mode")
        if mode != "ask" and not conv.project_id:
            raise DomainError("先给这段对话选一个项目（/项目），Agent 才有代码可改。", code="no_project")
        opts["chat_mode"] = mode
    if opts != (conv.options or {}):
        conv.options = opts
    if archived is None:   # archiving does not move the chat to the top
        conv.updated_at = func.now()
    session.flush()
    return conv


def answer_permission(session: Session, conv_id: int, msg_id: int, request_id: str, *, allow: bool,
                      always: bool = False, reason: str = "") -> Conversation:
    """ADR-224: the owner's 允许 / 本对话总是允许 / 拒绝 on a risky step of the chat agent. The worker waiting
    in _chat_permission reads it within a second. “Always” is remembered for this conversation only, and never
    for what only a person may allow."""
    conv = get(session, conv_id)
    msg = session.get(ConversationMessage, msg_id, with_for_update=True)
    if msg is None or msg.conversation_id != conv.id or msg.status != "running":
        raise DomainError("这一步已经不在等了（回答写完了或停下了）。", code="not_waiting", status=409)
    ask = ((msg.data or {}).get("live") or {}).get("ask") or {}
    if ask.get("request_id") != request_id:
        raise DomainError("这一步已经不在等了。", code="not_waiting", status=409)
    answers = dict((msg.data or {}).get("answers") or {})
    answers[request_id] = {"allow": bool(allow), "reason": reason.strip()[:300] or ("允许" if allow else "主人拒绝了")}
    msg.data = {**(msg.data or {}), "answers": answers}
    msg.updated_at = func.now()
    if allow and always and ask.get("key") and not ask.get("person_only"):
        rules = list((conv.options or {}).get("chat_allow") or [])
        if ask["key"] not in rules:
            conv.options = {**(conv.options or {}), "chat_allow": [*rules, str(ask["key"])][-50:]}
    session.flush()
    return conv


def forget_allow(session: Session, conv_id: int, key: str) -> Conversation:
    conv = get(session, conv_id)
    conv.options = {**(conv.options or {}),
                    "chat_allow": [k for k in (conv.options or {}).get("chat_allow") or [] if k != key]}
    session.flush()
    return conv


def stop(session: Session, conv_id: int) -> Conversation:
    """ADR-222 (/停, Esc): stop the agents' answers in this conversation. A waiting answer is dropped; one being
    written is stopped by its worker within a second and keeps what was written so far."""
    conv = get(session, conv_id)
    for m in session.scalars(select(ConversationMessage).where(ConversationMessage.conversation_id == conv.id,
                                                               ConversationMessage.status.in_(("pending", "running")))
                             .with_for_update()):
        if m.status == "pending":
            m.status, m.text = "skipped", "已停下，没有回答。"
            m.locked_until = None
        else:
            m.data = {**(m.data or {}), "stop": True}
        m.updated_at = func.now()
    conv.updated_at = func.now()
    session.flush()
    from app.services import relay

    if relay.active(conv):   # ADR-267: 停 stops the whole relay, not one step of it
        relay.stop(session, conv)
    return conv


def follow_up(session: Session, conv_id: int, text: str, *, reviewer_too: bool = False,
              actor: str = "admin", attachments: list[str] | None = None,
              pages: list[dict[str, Any]] | None = None, relay: dict[str, Any] | None = None) -> Conversation:
    conv = get(session, conv_id)
    text = text.strip()
    files = _files(attachments)
    if not text and files:
        text = "（见附件）"
    if not text:
        raise DomainError("empty message", code="empty_message")
    session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text,
                                    data={**({"attachments": files} if files else {}),
                                          **({"pages": pages} if pages else {})}))
    conv.updated_at = func.now()
    if (conv.options or {}).get("archived"):   # ADR-223: writing in an archived chat brings it back
        conv.options = {**conv.options, "archived": False}
    session.flush()
    from app.services import ideas

    if ideas.found_from_follow_up(session, conv, text, actor=actor):
        return conv   # ADR-194: "同意，直接做" on a 今日点子 round founds the idea(s), like 批准立项
    if conv.developer_agent_id is None:
        dev = pick_agent(session, conv.project_id, "develop")
        conv.developer_agent_id = dev.id if dev else None
    if conv.developer_agent_id is None:
        _say(session, conv, "没有可用的 Agent 来回答。", kind="error")
        return conv
    from app.services import midway
    from app.services import relay as relay_svc

    if _relay(session, conv, text, relay) or relay_svc.takes_words(session, conv):
        return conv
    if not pages and midway.take(session, conv, text, files):   # ADR-266: it goes to the task at work
        return conv
    # ADR-223: words sent while the agent is still busy are queued, like in Claude Code: a reply still waiting
    # to start is replaced by one after the newest words, so it answers them all at once.
    for waiting in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.status == "pending",
            ConversationMessage.author == "agent", ConversationMessage.role == "developer",
            ConversationMessage.kind == "answer").with_for_update(skip_locked=True)):
        session.delete(waiting)
    session.flush()
    _queue_reply(session, conv, "developer", "answer", purpose="follow_up")
    if reviewer_too:
        _queue_reply(session, conv, "reviewer", "review", purpose="review")
    return conv


def again(session: Session, conv_id: int, speed: str) -> Conversation:
    """ADR-250: the latest question answered again, "fast" (the owner does not want to wait: an answer still being
    written is stopped) or "deep" (the quick answer was not enough)."""
    conv = get(session, conv_id)
    if conv.developer_agent_id is None or conv.kind not in ("question", "task"):
        raise DomainError("这段对话不能换快慢重答。", code="not_a_chat")
    if speed == "deep" and session.scalar(select(exists().where(
            ConversationMessage.conversation_id == conv.id,
            ConversationMessage.status.in_(("pending", "running"))))):
        raise DomainError("还在回答，等它写完再想深一点。", code="still_answering", status=409)
    stop(session, conv_id)
    msg = _queue_reply(session, conv, "developer", "answer", purpose="follow_up")
    if msg is not None:
        msg.data = {**(msg.data or {}), "speed": speed, "again": speed}
    session.flush()
    return conv


def get(session: Session, conv_id: int) -> Conversation:
    conv = session.get(Conversation, conv_id)
    if conv is None:
        raise NotFound(f"conversation {conv_id} not found")
    return conv


# --------------------------------------------------------------------------- task progress


def _name(session: Session, agent_id: str | None) -> str:
    if not agent_id:
        return "Agent"
    a = session.get(AgentInstance, agent_id)
    return (a.display_name or a.id) if a else agent_id


def on_task_state(session: Session, task: Task, src: str, dst: str, reason: str) -> None:
    """Called by every task state change: a progress note in the order's conversation, and the conclusion
    once every task of the order is finished."""
    conv_id = (task.metadata_json or {}).get("conversation_id")
    if not conv_id:
        return
    conv = session.get(Conversation, int(conv_id))
    if conv is None:
        return
    from app.services.assignment import current_agents

    who = current_agents(session, task.id)
    label = f"#{task.id} {task.title[:60]}"
    text = None
    if dst == "running" and src == "queued":
        text = f"▶ {label}：{_name(session, who.get('developer'))} 开始开发"
        if task.review_cycle and task.review_cycle > 1:
            text += f"（第 {task.review_cycle} 轮）"
    elif dst == "reviewing":
        text = f"🔍 {label}：开发完成，{_name(session, who.get('reviewer'))} 在审核"
    elif dst == "rework":
        text = f"↻ {label}：审核提出修改意见，开发正在返工"
    elif dst == "completed":
        text = f"✅ {label}：已完成"
    elif dst == "failed" and (task.metadata_json or {}).get("retry_pending"):
        text = f"⚠ {label}：这一步出错（{reason[:160]}），平台会自动重试"
    elif dst in ("failed", "blocked"):
        # ADR-181: only say "it retries by itself" when it does; otherwise what stopped it and what to do.
        text = _stopped_note(session, task, label, reason)
    elif dst == "cancelled":
        text = f"✖ {label}：已取消"
    if text:
        _say(session, conv, text, task_id=task.id, data={"state": dst})
    if dst in ("completed", "cancelled"):
        from app.services import cards

        cards.on_task_end(session, task, dst)   # ADR-265..267: open cards close, 做好了 is posted
    if dst in ("completed", "cancelled", "failed"):
        _maybe_conclude(session, conv)


def _stopped_note(session: Session, task: Task, label: str, reason: str) -> str:
    from app.services import explain

    card = None
    try:
        with session.begin_nested():
            card = explain.explain(session, task)
    except Exception:  # noqa: BLE001 - the note falls back to the raw reason
        card = None
    if card and card.get("headline"):
        return f"⏸ {label}：停下了，{card['headline']}。{card.get('fix', '')}".strip()
    return f"⏸ {label}：停下了（{reason[:160]}），要你看一下"


def _ended(task: Task) -> bool:
    """Finished for this order: completed, cancelled, or failed with no automatic retry following."""
    if task.state in ("completed", "cancelled"):
        return True
    return task.state == "failed" and not (task.metadata_json or {}).get("retry_pending")


def _maybe_conclude(session: Session, conv: Conversation) -> None:
    """The conclusion once every task of the order has ended. A task that failed for good ends the order too
    (ADR-181: before, the conversation waited for ever and only said "the platform retries"). When the owner
    later retries and the outcome changes, a new conclusion follows; the same outcome is concluded once."""
    if (conv.options or {}).get("cards_only"):
        return   # made for a task's cards (services/cards.py): nobody asked for a conclusion here
    tasks = linked_tasks(session, conv.id)
    if not tasks or not all(_ended(t) for t in tasks) or all(t.state == "cancelled" for t in tasks):
        return
    from app.services import cards

    if len(tasks) == 1 and cards.find(session, conv.id, "result", task_id=tasks[0].id):
        return   # ADR-267: "做好了，看看是不是你要的" is the conclusion
    outcome = {str(t.id): t.state for t in tasks}
    last = session.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.kind == "conclusion")
        .order_by(ConversationMessage.id.desc()).limit(1))
    if last is not None and (last.data or {}).get("outcome", outcome) == outcome:
        return   # older conclusions (before ADR-181) have no outcome: they count as this one
    if conv.developer_agent_id is None:
        dev = pick_agent(session, conv.project_id, "develop")
        conv.developer_agent_id = dev.id if dev else None
    msg = _queue_reply(session, conv, "developer", "conclusion", purpose="conclusion")
    if msg is not None:
        msg.data = {**(msg.data or {}), "outcome": outcome}


def on_task_gave_up(session: Session, task: Task) -> None:
    """The automatic retry announced in the conversation did not happen after all (agent_run._really_failed)."""
    conv_id = (task.metadata_json or {}).get("conversation_id")
    conv = session.get(Conversation, int(conv_id)) if conv_id else None
    if conv is None or task.state != "failed":
        return
    _say(session, conv, _stopped_note(session, task, f"#{task.id} {task.title[:60]}", task.state_reason or ""),
         task_id=task.id, data={"state": "failed"})
    _maybe_conclude(session, conv)


# --------------------------------------------------------------------------- workers


def claim_next(session: Session) -> int | None:
    """The oldest waiting reply whose conversation has nothing earlier still waiting (the reviewer reads
    the developer's answer first). Expired claims (a worker that died) go back to waiting."""
    # ADR-181: a reply whose worker died on every try (it crashed the worker, or the worker was killed) stops
    # after MAX_ATTEMPTS like any failed answer, instead of going back to waiting for ever.
    session.execute(update(ConversationMessage)
                    .where(ConversationMessage.status == "running", ConversationMessage.locked_until < func.now(),
                           ConversationMessage.attempts >= MAX_ATTEMPTS)
                    .values(status="failed", kind="error", locked_until=None, updated_at=func.now(),
                            text="回答时平台中断了两次，没能回答。请再问一次。"))
    session.execute(update(ConversationMessage)
                    .where(ConversationMessage.status == "running", ConversationMessage.locked_until < func.now())
                    .values(status="pending"))
    earlier = aliased(ConversationMessage)
    from app.services import drain

    q = (select(ConversationMessage)
         .where(ConversationMessage.status == "pending",
                # ADR-209: a reply waiting for its video sets a time to look again
                or_(ConversationMessage.locked_until.is_(None), ConversationMessage.locked_until <= func.now()),
                ~exists().where(earlier.conversation_id == ConversationMessage.conversation_id,
                                earlier.id < ConversationMessage.id,
                                earlier.status.in_(("pending", "running", "machine")))))   # ADR-203
    if drain.active(session):
        # ADR-206: waiting to rebuild. Only an agent already working in a terminal takes its next step (work in
        # flight finishes); new answers and brainstorm turns wait and start after the rebuild.
        q = q.where(ConversationMessage.conversation_id.in_(drain.terminal_conversations()))
    msg = session.scalar(
        q
        .order_by(ConversationMessage.id)
        .with_for_update(of=ConversationMessage, skip_locked=True)
        .limit(1))
    if msg is None:
        return None
    msg.status = "running"
    msg.attempts += 1
    msg.locked_until = _now() + LEASE
    msg.updated_at = func.now()
    session.flush()
    return msg.id


def history(session: Session, conv_id: int, before_id: int) -> list[dict[str, Any]]:
    rows = list(session.scalars(select(ConversationMessage)
                                .where(ConversationMessage.conversation_id == conv_id,
                                       ConversationMessage.id < before_id,
                                       ConversationMessage.status == "done")
                                .order_by(ConversationMessage.id.desc()).limit(HISTORY_MESSAGES)))
    out = []
    for m in reversed(rows):
        if m.author == "owner":
            who = "owner"
        elif m.author == "agent":
            who = f"{m.role} agent {m.agent_id}"
        else:
            who = "platform"
        text = m.text[:3000]
        files = (m.data or {}).get("attachments") or [] if m.author == "owner" else []
        if files:   # ADR-223: where the agent finds them (read pictures and documents with Read)
            from app.services.chat_files import in_workspace

            text += "\n[attachments, open with the Read tool: " + ", ".join(
                in_workspace(a) for a in files if isinstance(a, dict)) + "]"
        out.append({"id": m.id, "who": who, "text": text,
                    **({"steered": True} if (m.data or {}).get("steered") else {})})
    return out


# --------------------------------------------------------------------------- read


def message_out(m: ConversationMessage, names: dict[str, str]) -> dict[str, Any]:
    from app.services import webpages

    return {"id": m.id, "author": m.author, "agent_id": m.agent_id,
            "agent_name": names.get(m.agent_id or "", m.agent_id or ""), "role": m.role, "kind": m.kind,
            "text": m.text, "data": webpages.shown(m.data or {}), "task_id": m.task_id, "status": m.status,
            "created_at": m.created_at, "updated_at": m.updated_at}


def _names(session: Session) -> dict[str, str]:
    return {a.id: a.display_name or a.id for a in session.scalars(select(AgentInstance))}


def conversation_out(session: Session, conv: Conversation, *, with_messages: bool = True) -> dict[str, Any]:
    names = _names(session)
    tasks = linked_tasks(session, conv.id)
    msgs = list(session.scalars(select(ConversationMessage).where(ConversationMessage.conversation_id == conv.id)
                                .order_by(ConversationMessage.id)))
    last = next((m for m in reversed(msgs) if m.status == "done" and m.author != "owner"), None)
    return {
        "id": conv.id, "project_id": conv.project_id, "title": conv.title, "kind": conv.kind,
        "developer_agent_id": conv.developer_agent_id, "reviewer_agent_id": conv.reviewer_agent_id,
        "developer_name": names.get(conv.developer_agent_id or "", conv.developer_agent_id or ""),
        "reviewer_name": names.get(conv.reviewer_agent_id or "", conv.reviewer_agent_id or ""),
        "created_at": conv.created_at, "updated_at": conv.updated_at,
        "tasks": [{"id": t.id, "title": t.title, "state": t.state} for t in tasks],
        "thinking": any(m.status in ("pending", "running", "machine") for m in msgs),
        "model": str((conv.options or {}).get("chat_model") or ""),
        "effort": str((conv.options or {}).get("chat_effort") or ""),
        "archived": bool((conv.options or {}).get("archived")),
        "mode": str((conv.options or {}).get("chat_mode") or "ask"),
        "allow": list((conv.options or {}).get("chat_allow") or []),
        "delivered": list((conv.options or {}).get("chat_delivered") or []),
        "last": (last.text[:200] if last else ""),
        "messages": [message_out(m, names) for m in msgs] if with_messages else [],
    }


def fingerprint(session: Session, conv_id: int) -> str:
    """Changes whenever anything shown in the conversation changes (ADR-222: the stream sends it again)."""
    row = session.execute(select(func.count(ConversationMessage.id), func.max(ConversationMessage.updated_at),
                                 func.sum(func.length(ConversationMessage.text)))
                          .where(ConversationMessage.conversation_id == conv_id)).one()
    conv = session.get(Conversation, conv_id)
    tasks = session.execute(select(func.max(Task.updated_at), func.count(Task.id))
                            .where(Task.metadata_json.contains({"conversation_id": conv_id}))).one()
    return f"{row[0]}|{row[1]}|{row[2]}|{conv.updated_at if conv else ''}|{tasks[0]}|{tasks[1]}"


def recent(session: Session, project_id: int | None = None, limit: int = 20,
           archived: bool | None = None) -> list[Conversation]:
    # ADR-198: brainstorm discussions have their own page
    q = (select(Conversation).where(Conversation.kind.notin_(("brainstorm", "terminal")))   # ADR-201 too
         .order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(limit))
    if archived is not None:   # ADR-223
        flag = Conversation.options.contains({"archived": True})
        q = q.where(flag if archived else ~flag)
    if project_id is not None:
        q = q.where(Conversation.project_id == project_id)
    return list(session.scalars(q))
