"""Version 76: 头脑风暴, a light group discussion between agents (ADR-198)."""

from app.db import session_scope
from app.models import AgentInstance, Conversation
from tests.conftest import drain

API = "/api/v1"


def _get(client, cid):
    r = client.get(f"{API}/brainstorms/{cid}")
    assert r.status_code == 200, r.text
    return r.json()


def test_setup_defaults_to_two_providers(client):
    r = client.get(f"{API}/brainstorms/setup")
    assert r.status_code == 200, r.text
    setup = r.json()
    ids = setup["default_agent_ids"]
    assert len(ids) == 2 and setup["max_participants"] == 4 and setup["max_rounds"] == 3
    with session_scope() as s:
        a, b = (s.get(AgentInstance, i) for i in ids)
        assert a.provider_id != b.provider_id


def test_free_discussion_agents_read_each_other_then_summary(client):
    r = client.post(f"{API}/brainstorms", json={"topic": "周报要不要改成每天一句话？", "rounds": 2})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["kind"] == "brainstorm" and b["project_id"] is None and b["thinking"] is True
    parts = b["options"]["participants"]
    assert len(parts) == 2 and b["options"]["mode"] == "free" and b["options"]["sides"] == {}
    pending = [m for m in b["messages"] if m["status"] == "pending"]
    # two rounds of each participant in turn, then one summary
    assert [(m["agent_id"], m["data"].get("round")) for m in pending[:4]] == \
        [(parts[0], 1), (parts[1], 1), (parts[0], 2), (parts[1], 2)]
    assert pending[-1]["kind"] == "summary" and len(pending) == 5
    assert b["turns_total"] == 5 and b["turns_done"] == 0
    drain(50)
    b = _get(client, b["id"])
    assert b["thinking"] is False and b["turns_done"] == 5
    opinions = [m for m in b["messages"] if m["kind"] == "opinion"]
    assert all(m["status"] == "done" for m in opinions)
    # each turn read every turn before it: the second speaker heard the first
    assert "之前 0 条发言" in opinions[0]["text"]
    assert "之前 1 条发言" in opinions[1]["text"] and opinions[0]["agent_name"] in opinions[1]["text"]
    assert "之前 3 条发言" in opinions[3]["text"]
    summary = b["messages"][-1]
    assert summary["kind"] == "summary" and "结论" in summary["text"] and "读了 4 条发言" in summary["text"]
    assert b["summary"].startswith(summary["text"][:50])
    assert b["tokens"] == 5 * 120   # usage of every turn is shown
    # not in 指令与回答, but listed on its own page
    assert all(c["id"] != b["id"] for c in client.get(f"{API}/conversations").json())
    assert [x["id"] for x in client.get(f"{API}/brainstorms").json()] == [b["id"]]


def _third_agent():
    with session_scope() as s:
        src = s.get(AgentInstance, "claude-01")
        s.add(AgentInstance(id="claude-03", provider_id=src.provider_id, display_name="Claude 3", adapter=src.adapter,
                            capabilities=list(src.capabilities or []), config_json=dict(src.config_json or {}),
                            enabled=True))


def test_debate_sides_and_neutral_judge(client):
    _third_agent()
    with session_scope() as s:
        agents = [a.id for a in s.query(AgentInstance).filter(AgentInstance.enabled.is_(True))
                  .order_by(AgentInstance.id)]
    assert len(agents) >= 3
    r = client.post(f"{API}/brainstorms", json={"topic": "该不该把本机 CI 换成 another runner tool", "mode": "debate",
                                                "rounds": 1, "agent_ids": agents[:2]})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["options"]["sides"] == {agents[0]: "pro", agents[1]: "con"}
    assert b["options"]["summarizer"] not in agents[:2]   # a neutral agent judges when there is one
    drain(50)
    b = _get(client, b["id"])
    pro, con = [m for m in b["messages"] if m["kind"] == "opinion"]
    assert "正方" in pro["text"] and "反方" in con["text"]
    assert "（正方）" in con["text"]   # the 反方 heard the 正方, labelled with the side
    # the judge's instructions say it did not argue
    from app.services import brainstorm

    with session_scope() as s:
        conv = s.get(Conversation, b["id"])
        from app.models import ConversationMessage

        summary = s.get(ConversationMessage, b["messages"][-1]["id"])
        assert "did not argue" in brainstorm.instructions(s, conv, summary)
        assert "AGAINST" in brainstorm.instructions(s, conv, s.get(ConversationMessage, con["id"]))


def test_validation(client):
    assert client.post(f"{API}/brainstorms", json={"topic": "x", "rounds": 4}).status_code == 422
    assert client.post(f"{API}/brainstorms", json={"topic": "x", "mode": "vote"}).status_code == 422
    with session_scope() as s:
        one = s.query(AgentInstance).filter(AgentInstance.enabled.is_(True)).order_by(AgentInstance.id).first().id
    r = client.post(f"{API}/brainstorms", json={"topic": "x", "mode": "debate", "agent_ids": [one]})
    assert r.status_code in (400, 422) and "debate_needs_two" in r.text
    r = client.post(f"{API}/brainstorms", json={"topic": "x", "agent_ids": ["nobody"]})
    assert r.status_code in (400, 422) and "agent_unavailable" in r.text
    # a single agent is fine for a free discussion
    assert client.post(f"{API}/brainstorms", json={"topic": "x", "agent_ids": [one], "rounds": 1}).status_code == 201


def test_follow_up_skips_waiting_turns_and_answers_owner(client):
    b = client.post(f"{API}/brainstorms", json={"topic": "午饭吃什么", "rounds": 3}).json()
    from app.services import conversations as conv_svc
    from app.workflows import chat

    with session_scope() as s:
        first = conv_svc.claim_next(s)
    chat.run_reply(first)   # one turn spoken, 5 opinions + summary still waiting
    r = client.post(f"{API}/brainstorms/{b['id']}/messages", json={"text": "预算 30 元以内", "rounds": 1})
    assert r.status_code == 201, r.text
    b = r.json()
    assert any("跳过了 6 条" in m["text"] for m in b["messages"] if m["author"] == "platform")
    assert all(m["status"] != "skipped" for m in b["messages"])   # skipped turns are not shown
    drain(50)
    b = _get(client, b["id"])
    after = b["messages"][[m["text"] for m in b["messages"]].index("预算 30 元以内"):]
    opinions = [m for m in after if m["kind"] == "opinion"]
    assert len(opinions) == 2 and all("预算 30 元以内" in m["text"] for m in opinions)
    assert opinions[0]["data"]["round"] == 4   # rounds keep counting after the skipped ones
    assert after[-1]["kind"] == "summary" and after[-1]["status"] == "done"


def test_summarize_now_and_stop(client):
    b = client.post(f"{API}/brainstorms", json={"topic": "要不要换显示器", "rounds": 3}).json()
    r = client.post(f"{API}/brainstorms/{b['id']}/summarize")
    assert r.status_code == 200, r.text
    b = r.json()
    waiting = [m for m in b["messages"] if m["status"] == "pending"]
    assert [m["kind"] for m in waiting] == ["summary"]   # the summary already queued is enough
    drain(20)
    assert _get(client, b["id"])["messages"][-1]["status"] == "done"

    b2 = client.post(f"{API}/brainstorms", json={"topic": "停下测试", "rounds": 2}).json()
    b2 = client.post(f"{API}/brainstorms/{b2['id']}/stop").json()
    assert b2["thinking"] is False and any("讨论已停止" in m["text"] for m in b2["messages"])
    drain(20)
    assert not [m for m in _get(client, b2["id"])["messages"] if m["author"] == "agent"]


def test_failed_turn_retries_same_agent_then_discussion_goes_on(client):
    with session_scope() as s:
        agents = [a for a in s.query(AgentInstance).filter(AgentInstance.enabled.is_(True)).order_by(AgentInstance.id)]
        bad = next(a for a in agents if a.adapter == "mock")
        bad.config_json = {**(bad.config_json or {}), "answer_scenario": "answer_fail"}
        other = next(a for a in agents if a.id != bad.id and a.provider_id != bad.provider_id)
        bad_id, other_id = bad.id, other.id
    b = client.post(f"{API}/brainstorms", json={"topic": "x", "rounds": 1, "agent_ids": [bad_id, other_id]}).json()
    drain(50)
    b = _get(client, b["id"])
    first, second, summary = [m for m in b["messages"] if m["author"] == "agent"]
    assert first["status"] == "failed" and first["agent_id"] == bad_id   # it did not speak as someone else
    assert "没能回答" in first["text"]
    assert second["status"] == "done" and second["kind"] == "opinion"
    # the summary was the failing agent's; on the second try the other participant writes it
    assert summary["kind"] == "summary" and summary["status"] == "done" and summary["agent_id"] == other_id


def test_to_task_and_to_idea(client, project):
    b = client.post(f"{API}/brainstorms", json={"topic": "加一个导出按钮？", "rounds": 1}).json()
    drain(50)
    r = client.post(f"{API}/conversations/{b['id']}/to-task", json={"start": False})
    assert r.status_code in (400, 422) and "no_project" in r.text
    r = client.post(f"{API}/conversations/{b['id']}/to-task", json={"start": False, "project_id": project["id"]})
    assert r.status_code == 201, r.text
    b = _get(client, b["id"])
    assert b["kind"] == "brainstorm" and b["project_id"] == project["id"]
    assert b["tasks"] and b["tasks"][0]["title"] == "做个最小版本"   # the summary's suggestion
    r = client.post(f"{API}/brainstorms/{b['id']}/to-idea", json={})
    assert r.status_code == 201, r.text
    idea_id = r.json()["idea_id"]
    pool = client.get(f"{API}/incubator/ideas").json()
    idea = next(i for i in (pool["ideas"] if isinstance(pool, dict) else pool) if i["id"] == idea_id)
    assert idea["source"] == "owner" and "头脑风暴" in idea["problem"] and "结论" in idea["problem"]


def test_delete(client):
    b = client.post(f"{API}/brainstorms", json={"topic": "删掉我", "rounds": 1}).json()
    assert client.delete(f"{API}/brainstorms/{b['id']}").status_code == 204
    assert client.get(f"{API}/brainstorms/{b['id']}").status_code == 404
    drain(10)   # its queued turns went with it


def test_web_access_for_brainstorm_answers_only(client):
    """ADR-199: brainstorm turns may search the web and open links; other answers and reviewers may not."""
    from app.adapters.claude import REVIEWER_TOOLS, WEB_TOOLS
    from app.adapters.policy import decide

    ws = "/tmp"
    assert decide("WebFetch", {"url": "https://x.io"}, role="answerer", workspace=ws, web=True).action == "allow"
    assert decide("WebSearch", {"query": "colibri"}, role="answerer", workspace=ws, web=True).action == "allow"
    assert decide("WebFetch", {"url": "https://x.io"}, role="answerer", workspace=ws).action == "deny"
    assert decide("WebFetch", {"url": "https://x.io"}, role="reviewer", workspace=ws).action == "deny"
    # web does not open anything else: still no shell, no writes
    assert decide("Bash", {"command": "ls"}, role="answerer", workspace=ws, web=True).action == "deny"
    assert decide("Write", {"file_path": "/tmp/a"}, role="answerer", workspace=ws, web=True).action == "deny"
    assert set(WEB_TOOLS) == {"WebFetch", "WebSearch"} and not set(WEB_TOOLS) & set(REVIEWER_TOOLS)

    seen = []
    from app.adapters import mock as mock_mod

    orig = mock_mod.MockAgentAdapter.start_run

    async def spy(self, **kw):
        seen.append((kw["role"], bool(kw["context"].get("web")), kw["instructions"]))
        return await orig(self, **kw)

    mock_mod.MockAgentAdapter.start_run = spy
    try:
        client.post(f"{API}/brainstorms", json={"topic": "https://example.com 这个怎么样", "rounds": 1})
        drain(20)
    finally:
        mock_mod.MockAgentAdapter.start_run = orig
    assert seen and all(role == "answerer" and web for role, web, _ in seen)
    assert all("web access" in instr for _, _, instr in seen)
