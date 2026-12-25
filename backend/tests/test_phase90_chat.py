"""Version 90: 「对话」 talks like a Claude Code chat window (ADR-222).

One agent answers (the reviewer only on /审核), keeps its session for the whole conversation (resumed with only
what is new), streams its answer into the message as it writes, and stops when the owner says so."""

import threading
import time

from app.adapters import mock as mock_adapter
from app.adapters.prompts import CHAT_ROLE, chat_prompt, parse_chat_reply
from app.db import session_scope
from app.models import AgentInstance, Conversation, ConversationMessage
from tests.conftest import drain

API = "/api/v1"


def _conv(client, cid):
    r = client.get(f"{API}/conversations/{cid}")
    assert r.status_code == 200, r.text
    return r.json()


def _ask(client, project, text, **extra):
    r = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": text, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _scenario(name):
    with session_scope() as s:
        for a in s.query(AgentInstance).all():
            a.config_json = {**(a.config_json or {}), "answer_scenario": name}


def test_one_agent_answers_streamed_with_steps(client, project):
    c = _ask(client, project, "登录页用的是什么框架？")
    assert [m["role"] for m in c["messages"] if m["status"] == "pending"] == ["developer"]
    drain()
    c = _conv(client, c["id"])
    owner, dev = c["messages"]
    assert dev["status"] == "done" and "回答：登录页" in dev["text"] and dev["text"].endswith("（第 1 轮）")
    steps = [{k: st[k] for k in ("tool", "detail")} for st in dev["data"]["steps"]]
    assert steps == [{"tool": "Read", "detail": "README.md"}]
    assert "live" not in dev["data"] and not dev["data"].get("resumed")
    with session_scope() as s:
        kept = s.get(Conversation, c["id"]).options["chat_session"]
    assert kept["agent_id"] == dev["agent_id"] and kept["session_id"].startswith("mock-")
    assert kept["last_msg_id"] == dev["id"]


def test_follow_up_resumes_the_session_with_only_what_is_new(client, project, monkeypatch):
    seen = []
    real = mock_adapter.MockAgentAdapter.start_run

    async def spy(self, **kw):
        seen.append((kw["role"], dict(kw["context"])))
        return await real(self, **kw)

    monkeypatch.setattr(mock_adapter.MockAgentAdapter, "start_run", spy)
    c = _ask(client, project, "第一个问题")
    drain()
    r = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "接着问"})
    assert r.status_code == 201, r.text
    drain()
    c = _conv(client, c["id"])
    first, second = [m for m in c["messages"] if m["author"] == "agent"]
    assert second["text"].endswith("（第 2 轮）") and second["data"]["resumed"] is True
    assert [role for role, _ in seen] == [CHAT_ROLE, CHAT_ROLE]
    ctx = seen[1][1]
    assert ctx["resume_session"] and "resume_session" not in seen[0][1]
    # the resumed session gets only the new words, not the first question and its answer again
    assert [h["text"] for h in ctx["history"]] == ["接着问"]
    assert len([m for m in c["messages"] if m["role"] == "reviewer"]) == 0


def test_a_session_that_cannot_be_resumed_starts_again_with_the_history(client, project):
    c = _ask(client, project, "Q1")
    drain()
    _scenario("resume_fail")
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "Q2"})
    drain()
    c = _conv(client, c["id"])
    last = c["messages"][-1]
    assert last["status"] == "done" and "Q2" in last["text"] and last["text"].endswith("（第 1 轮）")
    assert not last["data"].get("resumed")
    with session_scope() as s:   # the new session is the conversation's from now on
        assert s.get(Conversation, c["id"]).options["chat_session"]["last_msg_id"] == last["id"]


def test_another_agent_does_not_resume_someone_elses_session(client, project):
    c = _ask(client, project, "Q1")
    drain()
    with session_scope() as s:
        conv = s.get(Conversation, c["id"])
        conv.options = {**conv.options, "chat_session": {**conv.options["chat_session"], "agent_id": "someone-else"}}
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "Q2"})
    drain()
    assert _conv(client, c["id"])["messages"][-1]["text"].endswith("（第 1 轮）")


def test_review_on_demand(client, project):
    c = _ask(client, project, "这样设计行吗")
    drain()
    r = client.post(f"{API}/conversations/{c['id']}/review")
    assert r.status_code == 201, r.text
    drain()
    c = _conv(client, c["id"])
    rev = c["messages"][-1]
    assert rev["role"] == "reviewer" and rev["status"] == "done" and "审核意见" in rev["text"]
    with session_scope() as s:
        a, b = s.get(AgentInstance, c["developer_agent_id"]), s.get(AgentInstance, rev["agent_id"])
        assert a.provider_id != b.provider_id


def test_stop_a_waiting_answer(client, project):
    c = _ask(client, project, "hi")
    r = client.post(f"{API}/conversations/{c['id']}/stop")
    assert r.status_code == 200, r.text
    dev = r.json()["messages"][-1]
    assert dev["status"] == "skipped" and r.json()["thinking"] is False
    assert drain() == 0


def test_answer_grows_while_written_and_stop_keeps_what_was_written(client, project):
    _scenario("chat_slow")
    c = _ask(client, project, "写一段长一点的回答")
    worker = threading.Thread(target=drain)
    worker.start()
    live = ""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and len(live) < 8:
        msg = _conv(client, c["id"])["messages"][-1]
        live = (msg["data"].get("live") or {}).get("text", "")
        time.sleep(0.1)
    assert live, "the answer should show up while it is being written"
    assert client.post(f"{API}/conversations/{c['id']}/stop").status_code == 200
    worker.join(30)
    dev = _conv(client, c["id"])["messages"][-1]
    assert dev["status"] == "done" and dev["data"]["stopped"] is True
    assert dev["text"] and live.startswith(dev["text"][: len(live)][:4])
    assert not dev["text"].endswith("（第 1 轮）")   # cut off before the end
    assert "live" not in dev["data"] and "stop" not in dev["data"]


def test_stream_sends_the_conversation_when_it_changes(client, project, monkeypatch):
    from app.api import conversations as api

    monkeypatch.setattr(api, "STREAM_SECONDS", 1.0)
    c = _ask(client, project, "hi")
    with client.stream("GET", f"{API}/conversations/{c['id']}/stream") as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        body = "".join(r.iter_text())
    events = [ln for ln in body.splitlines() if ln.startswith("data: ")]
    assert len(events) == 1 and f'"id":{c["id"]}' in events[0]   # unchanged after the first: sent once
    assert client.get(f"{API}/conversations/999999/stream").status_code == 404


def test_workspace_is_kept_for_the_conversation(client, project, monkeypatch):
    from app.workflows import chat

    used = []
    real = chat._chat_workspace
    monkeypatch.setattr(chat, "_chat_workspace", lambda p, cid: used.append(real(p, cid)) or used[-1])
    c = _ask(client, project, "Q1")
    drain()
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "Q2"})
    drain()
    assert len(used) == 2 and used[0] == used[1] and used[0].name == f"conv-{c['id']}" and used[0].exists()


def test_chat_prompt_and_reply_parser():
    p = chat_prompt("INSTR", {"project": "p", "history": [{"id": 1, "who": "owner", "text": "为什么?"}]})
    assert "INSTR" in p and "[owner] 为什么?" in p and "no JSON" in p
    resumed = chat_prompt("INSTR", {"resume_session": "s1", "kickoff": "KICK", "platform": "PLAT",
                                    "history": [{"id": 5, "who": "owner", "text": "再问"}]})
    assert "INSTR" not in resumed and "KICK" not in resumed and "PLAT" in resumed and "since your last" in resumed
    r = parse_chat_reply("好的，可以做。\n\n建议任务：登录页加记住我")
    assert r["reply"] == "好的，可以做。" and r["suggested_task"] == "登录页加记住我" and r["type"] == "answer.result"
    assert parse_chat_reply("just text")["suggested_task"] == ""


def test_claude_text_deltas():
    from types import SimpleNamespace as NS

    from app.adapters.claude import chat_delta

    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}}
    assert chat_delta(NS(event=delta, parent_tool_use_id=None)) == "你好"
    assert chat_delta(NS(event=delta, parent_tool_use_id="tool-1")) == ""   # a subagent's text
    thinking = {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "x"}}
    assert chat_delta(NS(event=thinking, parent_tool_use_id=None)) == ""


def test_overview_order_still_creates_tasks_and_answers(client, project):
    r = client.post(f"{API}/tasks/batch", json={"start": False, "tasks": [{"project_id": project["id"], "title": "t"}]})
    tid = r.json()[0]["id"]
    c = _ask(client, project, "做 t", task_ids=[tid])
    assert "Agent 先说说它的理解和计划" in c["messages"][1]["text"]
    drain(5)
    with session_scope() as s:
        roles = [m.role for m in s.query(ConversationMessage).filter_by(conversation_id=c["id"], author="agent")]
    assert roles[0] == "developer" and "reviewer" not in roles


def test_chat_folder_can_be_removed_by_a_plain_rm(client, project, monkeypatch):
    """restore.sh clears /workspaces with `rm -rf`: a folder whose subfolders are read-only cannot be removed
    (the stack CI's backup round trip failed on PR 145 this way)."""
    import os
    import subprocess
    from pathlib import Path

    from app.adapters import mock
    from app.services import gitrepo
    from app.workflows import chat

    used = []
    real = chat._chat_workspace
    monkeypatch.setattr(chat, "_chat_workspace", lambda p, cid: used.append(real(p, cid)) or used[-1])
    monkeypatch.setattr(mock.MockAgentAdapter, "supports_chat", True)
    with session_scope() as s:   # a real repository, so the folder is a real read-only snapshot
        from app.models import Project

        gitrepo.ensure_repo(s.get(Project, project["id"]))
    c = _ask(client, project, "Q1")
    drain()
    d = used[-1]
    assert any(d.iterdir()), "the snapshot should hold the project's files"
    # by mode, not os.access: the tests may run as root, which can remove anything
    folders = [d] + [Path(root) / x for root, dirs, _ in os.walk(d) for x in dirs]
    assert len(folders) > 1 and all(f.stat().st_mode & 0o200 for f in folders)
    assert subprocess.run(["rm", "-rf", str(d)]).returncode == 0 and not d.exists()
    assert c["id"]


def test_switch_agent_and_project(client, project):
    c = _ask(client, project, "Q1")
    drain()
    other = next(a for a in client.get(f"{API}/agents").json()
                 if a["enabled"] and a["id"] != c["developer_agent_id"] and "develop" in a["capabilities"])
    r = client.patch(f"{API}/conversations/{c['id']}", json={"developer_agent_id": other["id"], "title": "新名字"})
    assert r.status_code == 200, r.text
    assert r.json()["developer_agent_id"] == other["id"] and r.json()["title"] == "新名字"
    client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "Q2"})
    drain()
    last = _conv(client, c["id"])["messages"][-1]
    assert last["agent_id"] == other["id"] and last["text"].endswith("（第 1 轮）")   # its own new session
    p2 = client.post(f"{API}/projects", json={"name": "p2"}).json()
    r = client.patch(f"{API}/conversations/{c['id']}", json={"project_id": p2["id"]})
    assert r.json()["project_id"] == p2["id"]
    with session_scope() as s:
        assert "chat_session" not in s.get(Conversation, c["id"]).options
    bad = client.patch(f"{API}/conversations/{c['id']}", json={"developer_agent_id": "nope"})
    assert bad.status_code in (400, 409, 422)


def test_workbench_shows_progress_tasks_changes_and_sources(client, project):
    r = client.post(f"{API}/tasks/batch",
                    json={"start": True, "tasks": [{"project_id": project["id"], "title": "加个页脚"}]})
    tid = r.json()[0]["id"]
    c = _ask(client, project, "做加个页脚", task_ids=[tid])
    drain(40)
    r = client.get(f"{API}/conversations/{c['id']}/workbench")
    assert r.status_code == 200, r.text
    wb = r.json()
    assert [t["id"] for t in wb["tasks"]] == [tid] and wb["tasks"][0]["title"] == "加个页脚"
    types = {x["type"] for x in wb["timeline"]}
    assert "note" in types and "task.state_changed" in types, types
    assert all(x["task_id"] in (None, tid) for x in wb["timeline"])
    assert wb["changes"] and wb["changes"][0]["task_id"] == tid and wb["changes"][0]["files"]
    assert wb["sources"]["read"], wb["sources"]   # the chat agent's Read step
    assert client.get(f"{API}/conversations/999999/workbench").status_code == 404


def test_workbench_of_a_plain_question_is_empty_but_valid(client, project):
    c = _ask(client, project, "现在有几个任务？")
    drain(5)
    wb = client.get(f"{API}/conversations/{c['id']}/workbench").json()
    assert wb["tasks"] == [] and wb["changes"] == [] and wb["terminals"] == [] and wb["active"] is False


def test_stop_still_arrives_after_the_database_blinked(client, project, monkeypatch):
    """ADR-251 (PR 163): the look for 停下 failed once and ended; the answer then ran on to its end."""
    from app.workflows import chat

    real, blinks = chat._write_live, []

    def blink(msg_id, live):
        if len(blinks) < 3:
            blinks.append(1)
            raise RuntimeError("server closed the connection")
        return real(msg_id, live)

    monkeypatch.setattr(chat, "_write_live", blink)
    monkeypatch.setattr(chat, "LIVE_FLUSH_SECONDS", 0.1)
    _scenario("chat_slow")
    c = _ask(client, project, "写一段长一点的回答")
    worker = threading.Thread(target=drain)
    worker.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and _conv(client, c["id"])["messages"][-1]["status"] != "running":
        time.sleep(0.05)
    client.post(f"{API}/conversations/{c['id']}/stop")
    worker.join(30)
    dev = _conv(client, c["id"])["messages"][-1]
    assert len(blinks) == 3 and dev["status"] == "done" and dev["data"].get("stopped") is True, dev
    assert not dev["text"].endswith("（第 1 轮）")


def test_stop_while_the_question_is_put_together_is_not_lost(client, project, monkeypatch):
    """停下 right after sending: the worker was collecting what the agent needs and then wrote the message's data back
    as it had read it, without the stop."""
    from app.services import platform_status

    real, reached = platform_status.snapshot, threading.Event()

    def slow(*args, **kw):
        reached.set()
        time.sleep(1)
        return real(*args, **kw)

    started = []
    start = mock_adapter.MockAgentAdapter.start_run

    async def spy(self, **kw):
        started.append(kw["role"])
        return await start(self, **kw)

    monkeypatch.setattr(platform_status, "snapshot", slow)
    monkeypatch.setattr(mock_adapter.MockAgentAdapter, "start_run", spy)
    c = _ask(client, project, "写一段长一点的回答")
    worker = threading.Thread(target=drain)
    worker.start()
    assert reached.wait(20)
    assert client.post(f"{API}/conversations/{c['id']}/stop").status_code == 200
    worker.join(30)
    dev = _conv(client, c["id"])["messages"][-1]
    assert dev["data"].get("stopped") is True and dev["text"] == "已停下，没有回答。", dev
    assert started == []   # no agent, no quota
