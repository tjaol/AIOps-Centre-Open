"""ADR-224: the chat agent works in the conversation itself, like Claude Code desktop — its own worktree, permission
modes, 允许 / 拒绝 cards for risky steps, the changes file by file, undo one file, and 一键交付 into a task."""

import threading
import time

from app.db import session_scope
from app.models import AgentRun, Conversation, Task
from app.services import chat_work
from tests.conftest import drain

API = "/api/v1"


def _ask(client, project, text, **extra):
    r = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": text, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _say(client, cid, text):
    r = client.post(f"{API}/conversations/{cid}/messages", json={"text": text})
    assert r.status_code == 201, r.text
    return r.json()


def _conv(client, cid):
    return client.get(f"{API}/conversations/{cid}").json()


def _last_answer(client, cid):
    return [m for m in _conv(client, cid)["messages"] if m["author"] == "agent"][-1]


def test_modes_are_checked(client, project):
    c = _ask(client, project, "hi")
    drain()
    assert c["mode"] == "ask"
    r = client.patch(f"{API}/conversations/{c['id']}", json={"mode": "yolo"})
    assert r.status_code == 400 and "bad_mode" in r.text
    r = client.patch(f"{API}/conversations/{c['id']}", json={"mode": "accept_edits"})
    assert r.json()["mode"] == "accept_edits"
    q = client.post(f"{API}/conversations", json={"text": "无项目"}).json()
    r = client.patch(f"{API}/conversations/{q['id']}", json={"mode": "auto"})
    assert r.status_code == 400 and "no_project" in r.text


def test_agent_edits_its_worktree_and_the_changes_show_per_file(client, project):
    c = _ask(client, project, "加一行笔记", mode="accept_edits")
    assert c["mode"] == "accept_edits"
    drain()
    a = _last_answer(client, c["id"])
    assert a["status"] == "done" and "chat_notes.md" in a["text"]
    assert a["data"]["chat_mode"] == "accept_edits"
    assert [s["tool"] for s in a["data"]["steps"]] == ["Write"]
    assert a["data"]["steps"][0]["detail"] == "chat_notes.md"   # relative to the worktree, like Claude Code
    assert a["data"]["changes"]["files"][0]["path"] == "chat_notes.md"
    assert a["data"]["changes"]["added"] == 1
    d = client.get(f"{API}/conversations/{c['id']}/diff").json()
    assert d["branch"] == f"chat/conv-{c['id']}"
    f = d["files"][0]
    assert (f["path"], f["status"], f["added"]) == ("chat_notes.md", "added", 1)
    assert "+- 加一行笔记" in f["patch"]
    # the same worktree (and session) next turn: the file grows
    _say(client, c["id"], "再加一行")
    drain()
    a2 = _last_answer(client, c["id"])
    assert [s["tool"] for s in a2["data"]["steps"]] == ["Edit"] and a2["data"].get("resumed") is True
    assert client.get(f"{API}/conversations/{c['id']}/diff").json()["files"][0]["added"] == 2
    # the project's own branch is untouched while the chat works
    with session_scope() as s:
        conv = s.get(Conversation, c["id"])
        wt = chat_work.path(conv.project_id, conv.id)
    assert (wt / "chat_notes.md").exists()


def test_plain_questions_still_read_a_snapshot(client, project):
    c = _ask(client, project, "只是问问")
    drain()
    a = _last_answer(client, c["id"])
    assert "changes" not in a["data"] and a["data"]["chat_mode"] == "ask"
    r = client.get(f"{API}/conversations/{c['id']}/diff")
    assert r.status_code == 409 and "no_worktree" in r.text


def _wait_for_ask(client, cid, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        m = [x for x in _conv(client, cid)["messages"] if x["author"] == "agent"][-1]
        ask = (m["data"].get("live") or {}).get("ask")
        if ask:
            return m, ask
        time.sleep(0.1)
    raise AssertionError("no permission card showed up")


def test_risky_step_waits_for_the_owner_and_always_is_remembered(client, project):
    c = _ask(client, project, "danger 清掉 build", mode="accept_edits")
    worker = threading.Thread(target=drain)
    worker.start()
    m, ask = _wait_for_ask(client, c["id"])
    assert ask["tool"] == "Bash" and ask["input"]["command"] == "rm -rf build" and ask["key"] == "Bash:rm -rf"
    r = client.post(f"{API}/conversations/{c['id']}/permission",
                    json={"msg_id": m["id"], "request_id": ask["request_id"], "allow": True, "always": True})
    assert r.status_code == 200, r.text
    assert r.json()["allow"] == ["Bash:rm -rf"]
    worker.join(30)
    a = _last_answer(client, c["id"])
    assert "允许了" in a["text"] and "live" not in a["data"]
    assert a["data"]["steps"][0]["asked"] == "allowed"
    # answered too late: refused
    r = client.post(f"{API}/conversations/{c['id']}/permission",
                    json={"msg_id": m["id"], "request_id": ask["request_id"], "allow": True})
    assert r.status_code == 409
    # next time the same command runs without asking
    _say(client, c["id"], "danger 再清一次")
    drain()
    a = _last_answer(client, c["id"])
    assert "允许了" in a["text"] and a["data"]["steps"][0]["asked"] == "always"
    r = client.post(f"{API}/conversations/{c['id']}/allow/forget", json={"key": "Bash:rm -rf"})
    assert r.json()["allow"] == []


def test_deny_and_timeout(client, project, monkeypatch):
    c = _ask(client, project, "danger 删掉", mode="accept_edits")
    worker = threading.Thread(target=drain)
    worker.start()
    m, ask = _wait_for_ask(client, c["id"])
    client.post(f"{API}/conversations/{c['id']}/permission",
                json={"msg_id": m["id"], "request_id": ask["request_id"], "allow": False, "reason": "别删"})
    worker.join(30)
    a = _last_answer(client, c["id"])
    assert "被拒绝了" in a["text"] and a["data"]["steps"][0]["asked"] == "denied"
    from app.services import runtime_settings

    real = runtime_settings.get
    monkeypatch.setattr(runtime_settings, "get",
                        lambda s, k: 1 if k == "tool_approval_timeout_seconds" else real(s, k))
    _say(client, c["id"], "danger 没人理")
    drain()
    assert "被拒绝了" in _last_answer(client, c["id"])["text"]


def test_only_a_person_may_allow_is_never_remembered(client, project):
    from app.workflows.chat import allow_key

    assert allow_key("Bash", {"command": "npm test -- -x"}) == "Bash:npm test"
    assert allow_key("Write", {"file_path": "a"}) == "Write"
    # The agent itself asks for it: a card changed in the database is put back by the worker's next look (PR 170).
    c = _ask(client, project, "danger git push", mode="accept_edits")
    worker = threading.Thread(target=drain)
    worker.start()
    m, ask = _wait_for_ask(client, c["id"])
    assert ask["person_only"] and ask["key"] == ""
    r = client.post(f"{API}/conversations/{c['id']}/permission",
                    json={"msg_id": m["id"], "request_id": ask["request_id"], "allow": True, "always": True})
    worker.join(30)
    assert r.json()["allow"] == []


def test_manual_and_auto_modes_change_the_policy():
    from app.adapters.claude import chat_mode_decision
    from app.adapters.policy import Decision

    allow, ask = Decision("allow", "ok"), Decision("ask", "outside allowlist", "high")
    assert chat_mode_decision(allow, "Edit", {"file_path": "x"}, "manual").action == "ask"
    assert chat_mode_decision(allow, "Read", {"file_path": "x"}, "manual").action == "allow"
    assert chat_mode_decision(allow, "Edit", {"file_path": "x"}, "accept_edits").action == "allow"
    assert chat_mode_decision(ask, "Bash", {"command": "make"}, "auto").action == "allow"
    assert chat_mode_decision(ask, "Bash", {"command": "git push origin x"}, "auto").action == "ask"
    assert chat_mode_decision(Decision("deny", "no"), "Bash", {"command": "x"}, "auto").action == "deny"


def test_revert_one_file(client, project):
    c = _ask(client, project, "写笔记", mode="accept_edits")
    drain()
    with session_scope() as s:
        conv = s.get(Conversation, c["id"])
        wt = chat_work.path(conv.project_id, conv.id)
    (wt / "README.md").write_text("changed\n")
    d = client.get(f"{API}/conversations/{c['id']}/diff").json()
    assert sorted(f["path"] for f in d["files"]) == ["README.md", "chat_notes.md"]
    d = client.post(f"{API}/conversations/{c['id']}/revert", json={"path": "chat_notes.md"}).json()
    assert [f["path"] for f in d["files"]] == ["README.md"] and not (wt / "chat_notes.md").exists()
    d = client.post(f"{API}/conversations/{c['id']}/revert", json={"path": "README.md"}).json()
    assert d["files"] == [] and (wt / "README.md").read_text() != "changed\n"
    r = client.post(f"{API}/conversations/{c['id']}/revert", json={"path": "../../etc/passwd"})
    assert r.status_code == 400


def test_deliver_makes_a_task_that_tests_the_chat_commit(client, project):
    c = _ask(client, project, "加笔记然后交付", mode="accept_edits")
    drain()
    r = client.post(f"{API}/conversations/{c['id']}/deliver", json={"title": "记笔记"})
    assert r.status_code == 201, r.text
    conv = r.json()
    assert len(conv["delivered"]) == 1 and conv["tasks"][0]["title"] == "记笔记"
    tid = conv["tasks"][0]["id"]
    assert "已交付成任务" in conv["messages"][-1]["text"]
    with session_scope() as s:
        meta = s.get(Task, tid).metadata_json
        assert meta["source"] == "chat" and meta["conversation_id"] == c["id"]
        commit = meta["chat_commit"]
    drain()
    with session_scope() as s:
        run = s.query(AgentRun).filter_by(task_id=tid, role="developer").order_by(AgentRun.id).first()
        assert run is not None and run.commit_sha == commit   # tested what the chat wrote, no new code
        assert s.get(Task, tid).metadata_json["base_sha"] == meta["chat_base"]
    # nothing new: refused; the 改动 view now starts from the delivered commit
    r = client.post(f"{API}/conversations/{c['id']}/deliver", json={"title": "again"})
    assert r.status_code == 409 and "nothing_to_deliver" in r.text
    assert client.get(f"{API}/conversations/{c['id']}/diff").json()["files"] == []


def test_deliver_refused_while_the_agent_works(client, project):
    c = _ask(client, project, "slow 慢慢写", mode="accept_edits")
    r = client.post(f"{API}/conversations/{c['id']}/deliver", json={})
    assert r.status_code == 409
    drain()


def test_plan_mode_reads_the_worktree_without_editing(client, project):
    c = _ask(client, project, "先给个计划", mode="plan")
    drain()
    a = _last_answer(client, c["id"])
    assert a["status"] == "done" and a["data"]["chat_mode"] == "plan"
    assert all(s["tool"] not in ("Write", "Edit") for s in a["data"]["steps"])
    with session_scope() as s:
        conv = s.get(Conversation, c["id"])
        assert conv.options["chat_branch"] == f"chat/conv-{c['id']}"


def test_work_prompt_tells_the_agent_where_it_works():
    from app.adapters.prompts import CHAT_WORK_ROLE, prompt_for

    p = prompt_for(CHAT_WORK_ROLE, "x", {"history": [{"who": "owner", "text": "改一下"}], "chat_mode": "auto",
                                        "chat_branch": "chat/conv-9"})
    assert "chat/conv-9" in p and "commit" in p


def test_stop_on_the_permission_card_ends_the_answer(client, project, monkeypatch):
    """停下 while the 允许 / 拒绝 card waits: the agent is stopped there. It used to be told only "denied" and went on
    with the rest of its answer (seen with the real Claude Code, Dec 23)."""
    from app.adapters.mock import MockAgentAdapter
    from app.workflows import chat

    monkeypatch.setattr(chat, "LIVE_FLUSH_SECONDS", 3)   # the regular look comes later than the card's own
    told = []
    real = MockAgentAdapter.respond_to_approval

    async def respond(self, session_id, request_id, decision):
        told.append(decision)
        await real(self, session_id, request_id, decision)

    monkeypatch.setattr(MockAgentAdapter, "respond_to_approval", respond)
    c = _ask(client, project, "danger 清掉 build", mode="accept_edits")
    worker = threading.Thread(target=drain)
    worker.start()
    _wait_for_ask(client, c["id"])
    assert client.post(f"{API}/conversations/{c['id']}/stop").status_code == 200
    worker.join(30)
    a = _last_answer(client, c["id"])
    assert a["status"] == "done" and a["data"]["stopped"] is True and a["text"] == "已停下，没有回答。"
    assert told == [] and "live" not in a["data"] and "stop" not in a["data"]
    assert _conv(client, c["id"])["thinking"] is False
    _say(client, c["id"], "接着记一行")   # the conversation goes on
    drain()
    assert _last_answer(client, c["id"])["status"] == "done"
    assert "stopped" not in _last_answer(client, c["id"])["data"]
