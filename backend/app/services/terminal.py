"""Shared terminals (ADR-201): the agent working in a terminal, the owner taking over, questions about it.

The live connection (SSH or the machine agent) lives in the api process (`terminal_hub`). This module is the
part that only needs the database, so the hub, the API and the tests share it:

  - An agent works in steps. Each step is a `pending` conversation message with role `operator`; a worker
    asks the agent (read-only, no tools: it only sees the screen) and stores {say, command, status,
    wait_seconds}. `advance` (called by the hub every half second) types the command, waits until the screen
    has settled, then queues the next step. So whatever the agent does appears on the owner's screen first.
  - `controller` says who may type. Taking over pauses the agent (its unsent command is dropped); handing back
    queues a new step that reads the screen as the owner left it.
  - A command that looks dangerous (`machines.danger`) waits for the owner's 允许 when the session asks for it
    (default on). The owner's own keystrokes are never checked and never stored.
  - Questions ("问 Agent", with a quoted part of the screen) are ordinary answers in the same conversation.
  - 催一下 (ADR-221): the owner sees no progress and nudges the agent: whatever step it was waiting on is dropped
    and a new step reads the screen now, first telling the owner in Chinese what it is doing and waiting for.
    A step that typed nothing and only waits re-reads the screen by itself after STALL_SECONDS without output.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, Conversation, ConversationMessage, Machine, TerminalChunk, TerminalSession
from app.services import bookings as booking_svc
from app.services import conversations as conv_svc
from app.services import machines as machine_svc
from app.services.errors import DomainError
from app.services.redact import redact_text

KIND = "terminal"
DEFAULT_MAX_STEPS = 30
MAX_STEPS = 200
QUIET_SECONDS = 2.5          # the screen counts as settled after this long without output
MIN_WAIT_SECONDS = 1.5       # never read the screen sooner than this after typing
TYPE_HOLD_MAX_SECONDS = 20   # a command waits at most this long for a still-printing screen to go quiet
DEFAULT_WAIT_SECONDS = 120   # longest wait for a command that keeps printing
MAX_WAIT_SECONDS = 1800
TRANSCRIPT_CHARS = 12000     # what the agent sees of the screen
MAX_OPEN_SESSIONS = 8
STALL_SECONDS = 600         # ADR-221: a wait with no command and no new output re-reads the screen after this
NUDGE_NOTE_CHARS = 2000
AGENT_STATES = ("idle", "running", "paused", "done", "stopped", "failed")


def _now() -> float:
    return time.time()


def get(db: Session, session_id: int) -> TerminalSession:
    row = db.get(TerminalSession, session_id)
    if row is None:
        raise DomainError("terminal not found", status=404, code="not_found")
    return row


def _conv(db: Session, row: TerminalSession) -> Conversation:
    conv = db.get(Conversation, row.conversation_id) if row.conversation_id else None
    if conv is None:
        conv = Conversation(project_id=None, title=f"终端 · {row.machine_name}"[:300], kind=KIND,
                            options={"terminal_id": row.id})
        db.add(conv)
        db.flush()
        row.conversation_id = conv.id
    return conv


def create(db: Session, machine: Machine, *, cols: int = 120, rows: int = 32) -> TerminalSession:
    open_count = db.scalar(select(func.count()).select_from(TerminalSession)
                          .where(TerminalSession.status == "open")) or 0
    if open_count >= MAX_OPEN_SESSIONS:
        raise DomainError(f"已经开着 {open_count} 个终端：先关掉不用的", status=409, code="too_many_terminals")
    row = TerminalSession(machine_id=machine.id, machine_name=machine.name, status="open", controller="owner",
                          agent={"state": "idle", "confirm_danger": True}, cols=cols, rows=rows)
    db.add(row)
    db.flush()
    _conv(db, row)
    db.flush()
    return row


def note(db: Session, row: TerminalSession, text: str, *, kind: str = "progress") -> None:
    conv = _conv(db, row)
    conv_svc._say(db, conv, text, kind=kind)


def append_output(db: Session, session_id: int, text: str, source: str = "machine") -> None:
    """Store screen output (or an agent command / platform note) in the session log, secrets masked."""
    if not text:
        return
    db.add(TerminalChunk(session_id=session_id, source=source, data=redact_text(text)))
    row = db.get(TerminalSession, session_id)
    if row is not None and source == "machine":
        row.output_chars = (row.output_chars or 0) + len(text)
        row.updated_at = func.now()


def transcript(db: Session, session_id: int, limit: int = TRANSCRIPT_CHARS) -> str:
    """The last `limit` characters of the screen as plain text (what the agent and the log export see)."""
    out: list[str] = []
    size = 0
    for chunk in db.scalars(select(TerminalChunk).where(TerminalChunk.session_id == session_id)
                            .order_by(TerminalChunk.id.desc()).limit(4000)):
        if chunk.source == "machine":
            out.append(chunk.data)
            size += len(chunk.data)
        if size >= limit * 3:
            break
    return machine_svc.plain("".join(reversed(out)))[-limit:]


def full_log(db: Session, session_id: int) -> str:
    """The whole session as plain text, with who typed what (agent commands and platform notes marked)."""
    parts: list[str] = []
    for chunk in db.scalars(select(TerminalChunk).where(TerminalChunk.session_id == session_id)
                            .order_by(TerminalChunk.id)):
        if chunk.source == "machine":
            parts.append(chunk.data)
        else:
            parts.append(f"\n[{'Agent' if chunk.source == 'agent' else '平台'}] {chunk.data}\n")
    return machine_svc.plain("".join(parts))


# --------------------------------------------------------------------------- the agent


def _set_agent(row: TerminalSession, **changes: Any) -> None:
    row.agent = {**(row.agent or {}), **changes}
    row.updated_at = func.now()


def _operator_steps(db: Session, conv_id: int) -> list[ConversationMessage]:
    return list(db.scalars(select(ConversationMessage)
                           .where(ConversationMessage.conversation_id == conv_id,
                                  ConversationMessage.role == "operator")
                           .order_by(ConversationMessage.id)))


def _drop_open_steps(db: Session, conv_id: int, why: str) -> None:
    """Steps not yet run are skipped; a step whose command was not typed yet is marked handled (dropped)."""
    for m in _operator_steps(db, conv_id):
        if m.status == "pending":
            m.status = "skipped"
            m.updated_at = func.now()
        elif not (m.data or {}).get("handled"):
            m.data = {**(m.data or {}), "handled": True,
                      **({"dropped": why} if (m.data or {}).get("command") and not (m.data or {}).get("sent_at")
                         else {})}


def queue_step(db: Session, row: TerminalSession, *, reason: str = "", free: bool = False,
               extra: dict[str, Any] | None = None) -> ConversationMessage | None:
    """The next step of the agent, or a pause when its step budget is used up. A `free` step (the owner's 催一下,
    the platform re-reading a stalled wait, ADR-221) does not use the budget."""
    agent = row.agent or {}
    steps = int(agent.get("steps") or 0)
    limit = int(agent.get("max_steps") or DEFAULT_MAX_STEPS)
    if steps >= limit and not free:
        _set_agent(row, state="paused")
        row.controller = "owner"
        note(db, row, f"Agent 已经走了 {steps} 步（上限 {limit}），先停下。"
                      "要它接着做，点「交还给 Agent」或再下一次指令。")
        return None
    conv = _conv(db, row)
    msg = ConversationMessage(conversation_id=conv.id, author="agent", agent_id=agent.get("agent_id"),
                              role="operator", kind="step", status="pending",
                              data={"step": steps + (0 if free else 1), **({"after": reason} if reason else {}),
                                    **(extra or {})})
    db.add(msg)
    if not free:
        _set_agent(row, steps=steps + 1)
    conv.updated_at = func.now()
    db.flush()
    from app.workers.queue import wake_workers

    wake_workers(db)
    return msg


def _pick_agent(db: Session, agent_id: str | None) -> AgentInstance:
    if agent_id:
        agent = db.get(AgentInstance, agent_id)
        if agent is None or not agent.enabled:
            raise DomainError("这个 Agent 不存在或没启用", status=422, code="bad_agent")
        return agent
    from app.services import preferred

    main = str(preferred.resolve(db, None).get("agent") or "")   # ADR-164: the main developer when there is one
    picked = db.get(AgentInstance, main) if main else None
    agent = picked if picked is not None and picked.enabled and picked.health != "unhealthy" \
        else conv_svc.pick_agent(db, None, "develop")
    if agent is None:
        raise DomainError("没有可用的 Agent：去 Agent 中心启用一个", status=409, code="no_agent")
    return agent


def _not_booked_by_other(db: Session, row: TerminalSession) -> None:
    """ADR-202: an agent does not start on a machine while someone else's booking is on."""
    held = booking_svc.held_by_other(db, row.machine_id)
    if held is not None:
        raise DomainError(booking_svc.held_message(row.machine_name, held), status=409, code="booked")


def start_agent(db: Session, row: TerminalSession, *, goal: str, agent_id: str | None = None,
                max_steps: int = DEFAULT_MAX_STEPS, confirm_danger: bool | None = None,
                extra: dict[str, Any] | None = None, first_command: str = "", first_say: str = "") -> None:
    """`extra` (ADR-203): where the work comes from (a brainstorm, a task) and `look_only` (changes need the
    owner's OK). `first_command` (ADR-204): one line the platform types before the agent's first step (fetching
    a task's code); the agent then reads the screen it left."""
    if row.status != "open":
        raise DomainError("终端已经关闭", status=409, code="closed")
    _not_booked_by_other(db, row)
    agent = _pick_agent(db, agent_id)
    conv = _conv(db, row)
    _drop_open_steps(db, conv.id, "新的指令")
    db.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=goal.strip(),
                               data={"goal": True, **({"brainstorm": extra["brainstorm"]}
                                                      if extra and extra.get("brainstorm") else {})}))
    row.agent = {k: v for k, v in (row.agent or {}).items() if k not in ("brainstorm", "look_only", "job", "task")}
    _set_agent(row, state="running", goal=goal.strip()[:4000], agent_id=agent.id, steps=0,
               max_steps=max(1, min(int(max_steps), MAX_STEPS)), **(extra or {}),
               **({"confirm_danger": bool(confirm_danger)} if confirm_danger is not None else {}))
    row.controller = "agent"
    db.flush()
    if first_command.strip():
        db.add(ConversationMessage(conversation_id=conv.id, author="agent", agent_id=agent.id, role="operator",
                                   kind="step", status="done", text=first_say or "平台先敲一条准备命令。",
                                   data={"step": 1, "command": first_command.strip(), "status": "continue",
                                         "wait_seconds": 600, "preset": True}))
        _set_agent(row, steps=1)
        db.flush()
        return
    queue_step(db, row)


def take_over(db: Session, row: TerminalSession) -> None:
    conv = _conv(db, row)
    was_running = (row.agent or {}).get("state") == "running"
    row.controller = "owner"
    if was_running:
        _set_agent(row, state="paused")
        _drop_open_steps(db, conv.id, "你接管了")
        note(db, row, "你接管了终端，Agent 暂停。看完或改完点「交还给 Agent」，它会先读一遍屏幕再接着做。")
    row.updated_at = func.now()


def hand_back(db: Session, row: TerminalSession, *, extra_steps: int = 0) -> None:
    if row.status != "open":
        raise DomainError("终端已经关闭", status=409, code="closed")
    agent = row.agent or {}
    if not agent.get("goal") or not agent.get("agent_id"):
        raise DomainError("还没有给 Agent 下过指令：先写要它做什么", status=409, code="no_goal")
    _not_booked_by_other(db, row)
    conv = _conv(db, row)
    _drop_open_steps(db, conv.id, "重新交还")
    steps = int(agent.get("steps") or 0)
    limit = int(agent.get("max_steps") or DEFAULT_MAX_STEPS)
    if steps >= limit:
        limit = min(steps + max(extra_steps, DEFAULT_MAX_STEPS), steps + MAX_STEPS)
    row.controller = "agent"
    _set_agent(row, state="running", max_steps=limit)
    note(db, row, "交还给 Agent：它先读一遍现在的屏幕，再接着做。")
    queue_step(db, row, reason="handed_back")


def stop_agent(db: Session, row: TerminalSession) -> None:
    conv = _conv(db, row)
    _drop_open_steps(db, conv.id, "已停止")
    if (row.agent or {}).get("state") in ("running", "paused"):
        _set_agent(row, state="stopped")
        note(db, row, "Agent 已停止。终端还开着，你可以接着用。")
    row.controller = "owner"


def decide(db: Session, row: TerminalSession, msg_id: int, allow: bool) -> None:
    msg = db.get(ConversationMessage, msg_id)
    if msg is None or msg.conversation_id != row.conversation_id or msg.role != "operator":
        raise DomainError("step not found", status=404, code="not_found")
    data = msg.data or {}
    if data.get("confirm") != "pending":
        raise DomainError("这条命令不在等确认", status=409, code="not_waiting")
    msg.data = {**data, "confirm": "allowed" if allow else "denied"}
    msg.updated_at = func.now()


def ask(db: Session, row: TerminalSession, *, question: str, quote: str = "", agent_id: str | None = None) -> None:
    """The owner asks about the screen (optionally quoting a part of it); an agent answers in words."""
    agent = _pick_agent(db, agent_id or (row.agent or {}).get("agent_id"))
    conv = _conv(db, row)
    text = question.strip()
    if quote.strip():
        text = "> " + "\n> ".join(quote.strip()[:4000].splitlines()) + "\n\n" + text
    db.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text,
                               data={"quote": quote.strip()[:4000]} if quote.strip() else {}))
    db.add(ConversationMessage(conversation_id=conv.id, author="agent", agent_id=agent.id, role="developer",
                               kind="answer", status="pending", data={"purpose": "terminal_question"}))
    conv.updated_at = func.now()
    db.flush()
    from app.workers.queue import wake_workers

    wake_workers(db)


def instruct(db: Session, row: TerminalSession, text: str) -> None:
    """Extra words for the agent while it works: its next step reads them."""
    conv = _conv(db, row)
    db.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text.strip(),
                               data={"instruction": True}))
    conv.updated_at = func.now()


def nudge(db: Session, row: TerminalSession, text: str = "") -> None:
    """催一下 (ADR-221): the agent reads the screen again right now, says what it is doing and waiting for, then goes
    on (or tries another way). The step it was waiting on is dropped; the command that step typed keeps running."""
    if row.status != "open":
        raise DomainError("终端已经关闭", status=409, code="closed")
    agent = row.agent or {}
    if not agent.get("goal") or not agent.get("agent_id"):
        raise DomainError("还没有给 Agent 下过指令：先写要它做什么", status=409, code="no_goal")
    conv = _conv(db, row)
    waiting = next((m for m in reversed(_operator_steps(db, conv.id))
                    if (m.data or {}).get("confirm") == "pending" and not (m.data or {}).get("handled")), None)
    if waiting is not None and agent.get("state") == "running":
        raise DomainError("Agent 在等你确认一条命令：先点「允许」或「拒绝」", status=409, code="waiting_confirm")
    words = text.strip()[:NUDGE_NOTE_CHARS]
    db.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask",
                               text="催一下：现在在做什么、在等什么？" + (f"\n{words}" if words else ""),
                               data={"nudge": True}))
    conv.updated_at = func.now()
    if agent.get("state") != "running" or row.controller != "agent":
        hand_back(db, row)   # paused / stopped / done: it picks the work up again, reading the screen first
        return
    _drop_open_steps(db, conv.id, "你催了一下")
    note(db, row, "你催了一下：Agent 马上重新看屏幕，先说清楚在做什么、在等什么，再接着做。")
    queue_step(db, row, reason="nudged", free=True, extra={"nudge": words or True})


def close(db: Session, row: TerminalSession, reason: str) -> None:
    if row.status == "closed":
        return
    if row.conversation_id:
        _drop_open_steps(db, row.conversation_id, "终端已关闭")
    if (row.agent or {}).get("state") in ("running", "paused"):
        _set_agent(row, state="stopped")
    row.status = "closed"
    row.closed_reason = reason[:500]
    row.closed_at = func.now()
    row.controller = "owner"
    note(db, row, f"终端已关闭：{reason}")


def close_all_open(db: Session, reason: str, machine_id: int | None = None) -> list[int]:
    q = select(TerminalSession).where(TerminalSession.status == "open")
    if machine_id is not None:
        q = q.where(TerminalSession.machine_id == machine_id)
    ids = []
    for row in db.scalars(q):
        close(db, row, reason)
        ids.append(row.id)
    return ids


# --------------------------------------------------------------------------- the driver


def _push(db: Session, row: TerminalSession, body: str) -> None:
    """Phone push (when set up) after the commit: the agent waits for the owner."""
    from app.services import notify

    notify.collect_page(db, "终端命令等你确认", body, f"/terminals/{row.id}", "terminal.confirm")


def advance(db: Session, session_id: int, *, last_output_at: float, output_chars: int,
            now: float | None = None) -> list[str]:
    """One look at an agent-driven session. Returns the text to type into the terminal (zero or one command).

    `last_output_at` is when the screen last changed (time.time()), `output_chars` how much it has printed so far.
    """
    now = _now() if now is None else now
    row = db.get(TerminalSession, session_id)
    if row is None or row.status != "open" or not row.conversation_id:
        return []
    agent = row.agent or {}
    if row.controller != "agent" or agent.get("state") != "running":
        return []
    steps = _operator_steps(db, row.conversation_id)
    open_steps = [m for m in steps if not (m.data or {}).get("handled") and m.status != "skipped"]
    if not open_steps:
        queue_step(db, row)
        return []
    msg = open_steps[-1]
    for older in open_steps[:-1]:   # only the newest step counts
        older.data = {**(older.data or {}), "handled": True}
    if msg.status in ("pending", "running"):
        return []
    data = dict(msg.data or {})
    if msg.status == "failed":
        msg.data = {**data, "handled": True}
        _set_agent(row, state="failed")
        row.controller = "owner"
        note(db, row, "Agent 这一步没能回答，已停下，终端交给你。可以点「交还给 Agent」再试。", kind="error")
        return []
    command = str(data.get("command") or "")
    status = str(data.get("status") or "continue")
    if command and not data.get("sent_at"):
        booked = booking_svc.held_by_other(db, row.machine_id)
        if booked is not None:   # ADR-202: someone else's booking began while the agent was working
            msg.data = {**data, "handled": True, "dropped": "别人的预约时间"}
            _set_agent(row, state="paused")
            row.controller = "owner"
            note(db, row, f"没敲：{command[:200]}。" + booking_svc.held_message(row.machine_name, booked)
                 + "。Agent 先停下，预约结束后点「交还给 Agent」接着做。", kind="error")
            return []
        confirm = data.get("confirm")
        if confirm == "denied":
            msg.data = {**data, "handled": True, "dropped": "你拒绝了"}
            note(db, row, f"你拒绝了：{command[:200]}。Agent 会换个做法。")
            queue_step(db, row, reason="denied")
            return []
        preset = bool(data.get("preset"))   # ADR-204: typed by the platform itself (fetching a task's code)
        why = machine_svc.danger(command) if agent.get("confirm_danger", True) and not preset else ""
        if not why and agent.get("look_only") and not preset:
            # ADR-203: a brainstorm's agent only looks unless the owner allowed changes for that discussion
            change = machine_svc.changes(command)
            why = f"{change}；头脑风暴里默认只看不改" if change else ""
        if why and confirm != "allowed":
            if confirm != "pending":
                msg.data = {**data, "confirm": "pending", "danger": why}
                msg.updated_at = func.now()
                note(db, row, f"Agent 要运行一条需要你确认的命令（{why}）：{command[:300]}。点「允许」或「拒绝」。")
                _push(db, row, f"{row.machine_name}：{command[:200]}")
            return []
        # never type into a screen that is still printing (a login banner, the last command's tail):
        # wait for it to go quiet, but not forever (a clock or a progress bar never stops)
        held = float(data.get("held_from") or now)
        if now - last_output_at < QUIET_SECONDS and now - held < TYPE_HOLD_MAX_SECONDS:
            if not data.get("held_from"):
                msg.data = {**data, "held_from": now}
            return []
        msg.data = {**data, "sent_at": now, "out_from": output_chars}
        msg.updated_at = func.now()
        append_output(db, row.id, command, source="agent")
        return [command]
    if status == "done":
        msg.data = {**data, "handled": True}
        _set_agent(row, state="done")
        row.controller = "owner"
        note(db, row, "Agent 说做完了，终端交还给你。")
        return []
    if status == "need_owner":
        msg.data = {**data, "handled": True}
        _set_agent(row, state="paused")
        row.controller = "owner"
        note(db, row, "Agent 需要你：" + (msg.text[:300] or "请看它的说明") + "。处理完点「交还给 Agent」。")
        return []
    # continue: wait until the screen settles (or the agent's longest wait), then the next step reads it
    started = float(data.get("sent_at") or data.get("answered_at") or now)
    wait = max(5, min(int(data.get("wait_seconds") or DEFAULT_WAIT_SECONDS), MAX_WAIT_SECONDS))
    if not data.get("answered_at") and not data.get("sent_at"):
        msg.data = {**data, "answered_at": now, "out_from": output_chars}
        return []
    # ADR-221: output that came while the agent was still thinking counts as new for a wait without a command
    # (Dec 15: the curl answer arrived during the step "等它输出结果", then the agent waited 30 minutes for more).
    seen = data.get("seen_chars") if not command else None
    printed = output_chars > int(seen if seen is not None else data.get("out_from") or 0)
    # quiet counts from the later of the last output and the typing: a command that prints nothing for a while
    # (or whose output is still on its way from the machine) must not look "settled" from older output
    settled = now - max(last_output_at, started) >= QUIET_SECONDS and now - started >= MIN_WAIT_SECONDS
    if not command:   # the agent chose to wait: for new output that then settles, or its wait time
        settled = settled and printed
    if settled or now - started >= wait:
        msg.data = {**data, "handled": True}
        queue_step(db, row)
    elif not command and not printed and now - started >= STALL_SECONDS:
        # ADR-221: a long wait with nothing new on the screen: look again (free) instead of sleeping on it
        msg.data = {**data, "handled": True}
        minutes = max(1, int((now - started) // 60))
        note(db, row, f"Agent 等了 {minutes} 分钟屏幕没有变化，平台让它重新看一下。")
        queue_step(db, row, reason="stalled", free=True, extra={"nudge": f"屏幕 {minutes} 分钟没有变化"})
    return []


# --------------------------------------------------------------------------- read


def session_out(db: Session, row: TerminalSession, *, live: dict[str, Any] | None = None) -> dict[str, Any]:
    conv = db.get(Conversation, row.conversation_id) if row.conversation_id else None
    messages = conv_svc.conversation_out(db, conv)["messages"] if conv is not None else []
    agent = dict(row.agent or {})
    names = {a.id: a.display_name or a.id for a in db.scalars(select(AgentInstance))}
    agent["agent_name"] = names.get(str(agent.get("agent_id") or ""), "")
    machine = db.get(Machine, row.machine_id) if row.machine_id else None
    last_step = next((m for m in reversed(messages) if m["role"] == "operator" and not (m["data"] or {}).get("preset")),
                     None)
    agent["last_step_at"] = last_step["created_at"] if last_step else None   # ADR-221: how long since it moved
    agent["stall_seconds"] = STALL_SECONDS
    waiting = next((m["id"] for m in reversed(messages)
                    if m["role"] == "operator" and (m["data"] or {}).get("confirm") == "pending"
                    and not (m["data"] or {}).get("handled")), None)
    return {"id": row.id, "machine_id": row.machine_id, "machine_name": row.machine_name,
            "machine_os": machine.os if machine else "", "connection": machine.connection if machine else "",
            "status": row.status, "closed_reason": row.closed_reason, "controller": row.controller, "agent": agent,
            "cols": row.cols, "rows": row.rows, "output_chars": row.output_chars,
            "created_at": row.created_at, "updated_at": row.updated_at, "closed_at": row.closed_at,
            "messages": messages, "waiting_confirm": waiting, "live": bool(live and live.get("connected"))}
