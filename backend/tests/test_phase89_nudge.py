"""Version 89: 催一下 — nudge an agent that seems stuck in a terminal (ADR-221).

Dec 15: a task's agent on the Mac said "推理请求还在运行，我再等它输出结果" and waited with no command; the curl answer
had already arrived (while it was thinking), so the platform waited for *more* output for up to 30 minutes and the
owner could not tell what it was doing. Covers: output seen during thinking counts, a long silent wait re-reads
the screen by itself, the owner's 催一下 (with a note) makes the agent report and go on, and the task page sees it.
"""

from __future__ import annotations

import time

import pytest

from app.adapters.prompts import operator_prompt
from app.db import session_scope
from app.models import ConversationMessage, Machine, TerminalSession
from app.services import terminal as terminal_svc
from app.services.errors import DomainError
from tests.conftest import drain

API = "/api/v1"


@pytest.fixture(autouse=True)
def _fast_driver(monkeypatch):
    monkeypatch.setattr(terminal_svc, "QUIET_SECONDS", 0.6)
    monkeypatch.setattr(terminal_svc, "MIN_WAIT_SECONDS", 0.3)


def _session():
    with session_scope() as s:
        m = s.query(Machine).filter(Machine.name == "box").one_or_none()
        if m is None:
            m = Machine(name="box", os="linux", connection="ssh", addresses=["127.0.0.1"], username="u")
            s.add(m)
            s.flush()
        return terminal_svc.create(s, m).id


def _steps(sid):
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        return [(m.status, dict(m.data or {}), m.text) for m in s.query(ConversationMessage)
                .filter(ConversationMessage.conversation_id == row.conversation_id,
                        ConversationMessage.role == "operator").order_by(ConversationMessage.id)]


def _advance(sid, *, quiet_since, chars, now):
    with session_scope() as s:
        return terminal_svc.advance(s, sid, last_output_at=quiet_since, output_chars=chars, now=now)


def _agent(sid):
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        return row.controller, dict(row.agent or {})


def _waiting_agent(goal="mock-wait for the server"):
    """An agent whose step typed nothing and waits (wait_seconds 1800), answered at `now`."""
    sid = _session()
    with session_scope() as s:
        terminal_svc.append_output(s, sid, "$ curl ... (running)\n")
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal=goal)
    drain(5)
    status, data, text = _steps(sid)[0]
    assert status == "done" and data["command"] == "" and "再等" in text
    return sid, int(data["seen_chars"])


def test_output_that_came_while_the_agent_was_thinking_counts_as_new(client):
    sid, seen = _waiting_agent()
    assert seen > 0
    now = time.time()
    # the curl answer printed while the agent was still thinking: before the answer was stored
    more = seen + 300
    assert _advance(sid, quiet_since=now - 5, chars=more, now=now) == []   # answered_at recorded now
    _advance(sid, quiet_since=now - 5, chars=more, now=now + 3)
    steps = _steps(sid)
    assert steps[0][1]["handled"] and len(steps) == 2, "the next step reads the finished screen right away"
    # nothing new at all: it keeps waiting (no spinning on an idle screen)
    sid2, seen2 = _waiting_agent()
    _advance(sid2, quiet_since=now - 5, chars=seen2, now=now)
    _advance(sid2, quiet_since=now - 5, chars=seen2, now=now + 60)
    assert len(_steps(sid2)) == 1


def test_a_long_silent_wait_rereads_the_screen_without_using_the_budget(client):
    sid, seen = _waiting_agent()
    now = time.time()
    _advance(sid, quiet_since=now - 5, chars=seen, now=now)
    _advance(sid, quiet_since=now - 5, chars=seen, now=now + terminal_svc.STALL_SECONDS - 5)
    assert len(_steps(sid)) == 1
    steps_before = _agent(sid)[1]["steps"]
    _advance(sid, quiet_since=now - 5, chars=seen, now=now + terminal_svc.STALL_SECONDS + 1)
    steps = _steps(sid)
    assert len(steps) == 2 and steps[1][1]["after"] == "stalled" and steps[1][1]["nudge"]
    assert _agent(sid)[1]["steps"] == steps_before   # free: a 3-hour wait does not eat the 60-step budget
    t = client.get(f"{API}/terminals/{sid}").json()
    assert any("屏幕没有变化" in m["text"] for m in t["messages"] if m["author"] == "platform")
    drain(5)
    # the agent was told why it is asked again, and answered (the mock says it was nudged)
    assert _steps(sid)[1][2].startswith("（被催）")


def test_nudge_drops_the_wait_and_the_agent_reports_first(client):
    sid, seen = _waiting_agent()
    now = time.time()
    _advance(sid, quiet_since=now - 5, chars=seen, now=now)
    with session_scope() as s:
        terminal_svc.nudge(s, s.get(TerminalSession, sid), "curl 已经返回了，看看 finish_reason")
    steps = _steps(sid)
    assert steps[0][1]["handled"] and steps[1][0] == "pending" and steps[1][1]["after"] == "nudged"
    assert steps[1][1]["nudge"] == "curl 已经返回了，看看 finish_reason"
    # what the agent is shown: the nudge block and the owner's note
    with session_scope() as s:
        from app.models import Conversation
        from app.workflows.chat import terminal_context

        row = s.get(TerminalSession, sid)
        msg = s.query(ConversationMessage).filter(ConversationMessage.conversation_id == row.conversation_id,
                                                  ConversationMessage.role == "operator") \
            .order_by(ConversationMessage.id.desc()).first()
        instructions, ctx, role = terminal_context(s, s.get(Conversation, row.conversation_id), msg)
        prompt = operator_prompt(instructions, ctx)
    assert role == "operator" and ctx["nudge"] == {"by": "owner", "note": "curl 已经返回了，看看 finish_reason"}
    assert "催一下" in prompt and "what exactly you are waiting for" in prompt and "finish_reason" in prompt
    assert any("催一下：现在在做什么" in h["text"] for h in ctx["history"] if h["who"] == "owner")
    drain(5)
    assert _steps(sid)[1][2].startswith("（被催）")
    t = client.get(f"{API}/terminals/{sid}").json()
    assert t["agent"]["last_step_at"] and t["agent"]["stall_seconds"] == terminal_svc.STALL_SECONDS


def test_nudge_hands_a_paused_agent_back_and_refuses_while_a_command_waits_for_ok(client):
    sid, _ = _waiting_agent()
    with session_scope() as s:
        terminal_svc.take_over(s, s.get(TerminalSession, sid))
    with session_scope() as s:
        terminal_svc.nudge(s, s.get(TerminalSession, sid))
    controller, agent = _agent(sid)
    assert controller == "agent" and agent["state"] == "running" and _steps(sid)[-1][0] == "pending"
    # a dangerous command is waiting for the owner's OK: 催 is not the answer to that
    sid2 = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid2), goal="danger: clean up")
    drain(5)
    now = time.time()
    _advance(sid2, quiet_since=now, chars=0, now=now)
    with session_scope() as s, pytest.raises(DomainError) as exc:
        terminal_svc.nudge(s, s.get(TerminalSession, sid2))
    assert exc.value.code == "waiting_confirm"
    # no goal yet: nothing to nudge
    sid3 = _session()
    with session_scope() as s, pytest.raises(DomainError) as exc:
        terminal_svc.nudge(s, s.get(TerminalSession, sid3))
    assert exc.value.code == "no_goal"


def test_nudge_endpoint_needs_a_live_terminal(client):
    sid, _ = _waiting_agent()
    r = client.post(f"{API}/terminals/{sid}/nudge", json={"text": "快点"})
    assert r.status_code == 409 and r.json()["code"] == "not_connected"
