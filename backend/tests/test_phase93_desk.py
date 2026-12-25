"""ADR-225 / ADR-226: what waits for the owner in one list (chat 允许 / 拒绝 cards, terminal commands) with a phone
push that opens the very card, and one search box over everything."""

import threading
import time

from app.api import ws as ws_module
from app.db import session_scope
from app.models import Conversation, ConversationMessage, Machine, TerminalSession, VideoNote
from app.services import notify
from app.workflows import chat as chat_flow
from tests.conftest import drain

API = "/api/v1"
OBSERVER = {"Authorization": "Bearer observer-token-1234567"}


def _until(check, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError("did not happen in time")


def test_a_chat_card_is_listed_pushed_and_gone_once_answered(client, project, monkeypatch):
    pushed = []
    monkeypatch.setattr(chat_flow, "PUSH_ASK_AFTER_SECONDS", 0)
    monkeypatch.setattr(notify, "enabled", lambda session=None: True)
    monkeypatch.setattr(notify, "send", lambda msg: pushed.append(msg) or True)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "danger 清掉 build",
                                                  "mode": "accept_edits"}).json()
    quiet = ws_module.fingerprint()
    worker = threading.Thread(target=drain)
    worker.start()
    (item,) = _until(lambda: client.get(f"{API}/waiting").json())
    assert (item["kind"], item["url"], item["conversation_id"]) == ("chat", f"/answers/{c['id']}", c["id"])
    assert item["ask"]["input"]["command"] == "rm -rf build" and item["until"]
    assert ws_module.fingerprint() != quiet   # open pages hear of it at once
    msg = _until(lambda: [m for m in pushed if m["event"] == "chat.permission"])[0]
    assert msg["url"].endswith(f"/answers/{c['id']}") and "rm -rf build" in msg["body"]
    r = client.post(f"{API}/conversations/{c['id']}/permission",
                    json={"msg_id": item["message_id"], "request_id": item["ask"]["request_id"], "allow": True})
    assert r.status_code == 200
    assert client.get(f"{API}/waiting").json() == []   # answered: gone before the agent goes on
    worker.join(30)
    assert len([m for m in pushed if m["event"] == "chat.permission"]) == 1


def test_an_answered_card_is_not_pushed(client, project, monkeypatch):
    pushed = []
    monkeypatch.setattr(notify, "enabled", lambda session=None: True)
    monkeypatch.setattr(notify, "send", lambda msg: pushed.append(msg) or True)
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "danger x",
                                                  "mode": "accept_edits"}).json()
    worker = threading.Thread(target=drain)
    worker.start()
    (item,) = _until(lambda: client.get(f"{API}/waiting").json())
    client.post(f"{API}/conversations/{c['id']}/permission",
                json={"msg_id": item["message_id"], "request_id": item["ask"]["request_id"], "allow": False})
    worker.join(30)
    assert [m for m in pushed if m["event"] == "chat.permission"] == []


def test_a_card_past_its_time_is_not_listed(client):
    with session_scope() as s:
        conv = Conversation(title="旧的", kind="question")
        s.add(conv)
        s.flush()
        s.add(ConversationMessage(conversation_id=conv.id, author="agent", status="running", data={"live": {
            "ask": {"request_id": "r1", "tool": "Bash", "input": {}, "until": "2020-01-01T00:00:00+00:00"}}}))
    assert client.get(f"{API}/waiting").json() == []


def _terminal(confirm="pending", state="running"):
    with session_scope() as s:
        m = Machine(name=f"我家的3090 {state}", os="linux")
        conv = Conversation(title="t", kind="terminal")
        s.add_all([m, conv])
        s.flush()
        t = TerminalSession(machine_id=m.id, machine_name=m.name, conversation_id=conv.id, controller="agent",
                            agent={"state": state, "goal": "g", "agent_id": "claude-01"})
        msg = ConversationMessage(conversation_id=conv.id, author="agent", role="operator", kind="step", status="done",
                                  data={"command": "sudo reboot", "confirm": confirm, "danger": "重启"})
        s.add_all([t, msg])
        s.flush()
        return t.id, msg.id


def test_a_terminal_command_waiting_for_a_yes_is_listed(client):
    before = ws_module.fingerprint()
    tid, mid = _terminal()
    assert ws_module.fingerprint() != before
    (item,) = client.get(f"{API}/waiting").json()
    assert (item["kind"], item["command"], item["reason"], item["url"]) == (
        "terminal", "sudo reboot", "重启", f"/terminals/{tid}")
    assert client.get(f"{API}/waiting", headers=OBSERVER).json() == []   # machines are the admin's only
    assert client.post(f"{API}/terminals/{tid}/steps/{mid}/deny").status_code == 200
    assert client.get(f"{API}/waiting").json() == []
    _terminal(state="stopped")
    assert client.get(f"{API}/waiting").json() == []


def test_approval_pushes_open_the_card_and_breakdowns_are_pushed():
    for category in ("tool", "final", "plan", "breakdown", "escalation"):
        msg = notify.build(7, "t", "approval.requested", {"category": category, "approval_id": 31})
        assert msg is not None and msg["url"].endswith("/approvals?focus=31"), category
    assert notify.build(7, "t", "approval.requested", {"category": "final"})["url"].endswith("/tasks/7")


def test_search_finds_everything_by_words_and_number(client, project):
    ids = [client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title, "description": d,
                                             "acceptance_criteria": ["x"], "submit": False}).json()["id"]
           for title, d in (("登录页加 记住我", "cookie 30 天"), ("导出 100% 进度", "a"))]
    with session_scope() as s:
        c = Conversation(title="日志怎么看", kind="question")
        b = Conversation(title="要不要换数据库", kind="brainstorm")
        t = Conversation(title="终端 日志", kind="terminal")
        s.add_all([c, b, t, VideoNote(key="k", url="https://v/1", title="数据库 入门")])
        s.flush()
        s.add(ConversationMessage(conversation_id=c.id, author="agent", 
                                  text="先看 worker 的输出，\n再看 Postgres 慢查询"))
        cid, bid = c.id, b.id

    def find(q, **kw):
        r = client.get(f"{API}/search", params={"q": q}, **kw)
        assert r.status_code == 200, r.text
        return [(h["kind"], h["id"]) for h in r.json()]

    assert find("记住我 登录") == [("task", ids[0])]          # any order
    assert find("COOKIE") == [("task", ids[0])]              # in the description, case ignored
    assert find(f"#{ids[1]}")[0] == ("task", ids[1]) and find(str(ids[1]))[0] == ("task", ids[1])
    assert find("100%") == [("task", ids[1])] and find("_") == []   # not wildcards
    (hit,) = client.get(f"{API}/search", params={"q": "postgres"}).json()
    assert (hit["kind"], hit["url"]) == ("chat", f"/answers/{cid}") and "Postgres 慢查询" in hit["detail"]
    assert ("chat", cid) in find("日志") and len(find("日志")) == 1   # terminals are not conversations to open
    assert {k for k, _ in find("数据库")} == {"brainstorm", "video"} and ("brainstorm", bid) in find("数据库")
    assert ("project", project["id"]) in find(project["name"])
    assert find("   ") == []
    _terminal()
    assert [k for k, _ in find("3090")] == ["machine"] and find("3090", headers=OBSERVER) == []
