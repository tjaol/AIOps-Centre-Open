"""Version 48: the agents answer the owner's orders in words (ADR-138)."""

from app.db import session_scope
from app.models import AgentInstance, ConversationMessage
from tests.conftest import drain

API = "/api/v1"


def _conv(client, cid):
    r = client.get(f"{API}/conversations/{cid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_question_gets_developer_answer_then_reviewer(client, project):
    # ADR-222: the reviewer answers too only when asked (review), see test_phase90_chat.py for the default
    r = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "登录页用的是什么框架？",
                                                   "review": True})
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["kind"] == "question" and c["thinking"] is True
    assert c["developer_agent_id"] and c["reviewer_agent_id"]
    assert c["developer_agent_id"] != c["reviewer_agent_id"]
    pending = [m for m in c["messages"] if m["status"] == "pending"]
    assert [m["role"] for m in pending] == ["developer", "reviewer"]
    drain()
    c = _conv(client, c["id"])
    assert c["thinking"] is False
    owner, dev, rev = c["messages"]
    assert owner["author"] == "owner" and owner["text"] == "登录页用的是什么框架？"
    assert dev["status"] == "done" and dev["role"] == "developer" and "回答：登录页" in dev["text"]
    assert dev["data"]["intent"] == "chat" and dev["data"]["steps"]   # ADR-222: a chat answer, streamed
    assert rev["status"] == "done" and rev["kind"] == "review" and "审核意见" in rev["text"]
    # Different providers answer (cross-provider, like the review).
    with session_scope() as s:
        a, b = s.get(AgentInstance, dev["agent_id"]), s.get(AgentInstance, rev["agent_id"])
        assert a.provider_id != b.provider_id


def test_reviewer_waits_for_developer(client, project):
    from app.services import conversations as svc

    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "hi", "review": True}).json()
    with session_scope() as s:
        first = svc.claim_next(s)
    with session_scope() as s:
        assert svc.claim_next(s) is None   # the reviewer's reply waits for the developer's
        assert s.get(ConversationMessage, first).role == "developer"
    assert c["id"]


def test_order_tasks_progress_and_conclusion(client, project):
    r = client.post(f"{API}/tasks/batch", json={"start": True, "tasks": [
        {"project_id": project["id"], "title": "add login", "metadata_json": {"mock_scenario": "pass"}}]})
    assert r.status_code == 201, r.text
    tid = r.json()[0]["id"]
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "add login",
                                                   "task_ids": [tid]}).json()
    assert c["kind"] == "task" and c["tasks"][0]["id"] == tid
    assert client.get(f"{API}/tasks/{tid}").json()["metadata_json"]["conversation_id"] == c["id"]
    drain(200)
    c = _conv(client, c["id"])
    state = client.get(f"{API}/tasks/{tid}").json()["state"]
    texts = [m["text"] for m in c["messages"]]
    dev = next(m for m in c["messages"] if m["role"] == "developer" and m["kind"] == "answer")
    assert "收到" in dev["text"]
    assert any("开始开发" in t for t in texts)
    assert any("在审核" in t for t in texts)
    if state == "awaiting_approval":   # tests run with APPROVAL_POLICY=all: approve like the owner would
        appr = client.get(f"{API}/approvals?status=pending&task_id={tid}").json()[0]
        assert client.post(f"{API}/approvals/{appr['id']}/approve",
                           json={"target_hash": appr["target_hash"]}).status_code == 200
        drain(200)
        c = _conv(client, c["id"])
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    kinds = [m["kind"] for m in c["messages"]]
    assert "conclusion" in kinds and any("已完成" in m["text"] for m in c["messages"])
    concl = next(m for m in c["messages"] if m["kind"] == "conclusion")
    assert concl["status"] == "done" and "结论" in concl["text"]
    assert kinds.count("conclusion") == 1


def test_follow_up_and_list(client, project):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "Q1"}).json()
    drain()
    r = client.post(f"{API}/conversations/{c['id']}/messages", json={"text": "Q2 追问", "reviewer_too": False})
    assert r.status_code == 201, r.text
    drain()
    c = _conv(client, c["id"])
    last = c["messages"][-1]
    assert last["role"] == "developer" and "Q2 追问" in last["text"]
    lst = client.get(f"{API}/conversations?project_id={project['id']}").json()
    assert lst[0]["id"] == c["id"] and lst[0]["messages"] == [] and lst[0]["last"]


def test_failed_answer_is_retried_then_reported(client, project):
    with session_scope() as s:
        for a in s.query(AgentInstance).all():
            a.config_json = {**(a.config_json or {}), "answer_scenario": "answer_fail"}
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "hi"}).json()
    drain()
    c = _conv(client, c["id"])
    dev = c["messages"][1]
    assert dev["status"] == "failed" and dev["kind"] == "error" and "没能回答" in dev["text"]
    assert c["thinking"] is False


def test_question_to_task(client, project):
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "能加个记住我吗"}).json()
    drain()
    r = client.post(f"{API}/conversations/{c['id']}/to-task", json={"title": "登录页加记住我", "start": False})
    assert r.status_code == 201, r.text
    c = r.json()
    assert c["kind"] == "task" and c["tasks"][0]["title"] == "登录页加记住我"


def test_observer_cannot_write(client, project):
    r = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "x"},
                    headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403


def test_answer_prompt_and_parser():
    from app.adapters.prompts import STRUCTURED_ROLES, answer_prompt, parse_answer

    assert "answerer" in STRUCTURED_ROLES
    p = answer_prompt("INSTR", {"project": "p", "history": [{"who": "owner", "text": "为什么?"}],
                                "tasks": [{"id": 1, "title": "t", "state": "running", "agents": {"developer": "a"}}]})
    assert "INSTR" in p and "[owner] 为什么?" in p and "#1 [running] t (developer a)" in p
    assert parse_answer('{"reply": "ok", "intent": "task", "plan": ["a"], "suggested_task": ""}')["plan"] == ["a"]
    # A plain-text answer is still shown rather than failing.
    assert parse_answer("just text")["reply"] == "just text"


def test_answers_see_live_platform_status(client, project, monkeypatch):
    """ADR-139: "how many agents are online" / "why did #N fail" are answered from real data."""
    from app.adapters.mock import MockAgentAdapter
    from app.models import Task
    from app.services.platform_status import referenced_task_ids

    assert referenced_task_ids("第 11 个任务为什么失败？#12 呢，任务 13 和 task 14") == [11, 12, 13, 14]
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "broken thing"}).json()["id"]
    with session_scope() as s:
        t = s.get(Task, tid)
        t.state, t.state_reason = "failed", "developer run 9 failed: JSONDecodeError: Expecting ',' delimiter"
        s.query(AgentInstance).filter(AgentInstance.id == "claude-02").update({"enabled": False})
    seen = []
    original = MockAgentAdapter.start_run

    async def spy(self, **kw):
        seen.append(kw["context"])
        return await original(self, **kw)

    monkeypatch.setattr(MockAgentAdapter, "start_run", spy)
    client.post(f"{API}/conversations",
                json={"project_id": project["id"], "text": f"现在几个 Agent 在线？#{tid} 为什么失败？"})
    drain()
    status = seen[0]["platform"]
    assert "enabled and not unhealthy (usable now)" in status and "claude-02" in status and "disabled" in status
    assert f"#{tid} [failed] broken thing" in status
    assert f"Task #{tid} \"broken thing\"" in status and "JSONDecodeError" in status
    from app.adapters.prompts import answer_prompt

    assert "<platform_status>" in answer_prompt("x", seen[0])
