"""Version 98: a question in the browser extension gets the fast or the thinking model by its kind (ADR-250)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.adapters import mock as mock_adapter
from app.adapters.claude import ClaudeCodeAdapter
from app.adapters.prompts import CHAT_ROLE, CHAT_WORK_ROLE, chat_prompt
from app.db import session_scope
from app.models import AgentInstance, Conversation, ConversationMessage
from app.services import answer_speed, conversations, runtime_settings
from app.workflows import agent_run
from tests.conftest import drain
from tests.test_adapters import _no_violations, collect, fake_codex, run  # noqa: F401
from tests.test_phase94_extension import API, PAGE, _item, ext  # noqa: F401


@pytest.fixture
def used(monkeypatch):
    """(agent, model, effort) of every start, and the context the agent got."""
    seen = []
    real_resolve, real_start = agent_run._resolve_adapter, mock_adapter.MockAgentAdapter.start_run

    async def resolve(agent, model="", effort=""):
        seen.append({"agent": agent.id, "provider": agent.provider_id, "model": model, "effort": effort})
        return await real_resolve(agent, model, effort)

    async def start(self, **kw):
        seen[-1].update(role=kw["role"], context=dict(kw["context"]))
        return await real_start(self, **kw)

    monkeypatch.setattr(agent_run, "_resolve_adapter", resolve)
    monkeypatch.setattr(mock_adapter.MockAgentAdapter, "start_run", start)
    return seen


def _only(provider):
    with session_scope() as s:
        for a in s.query(AgentInstance).all():
            a.enabled = a.provider_id == provider


def _chat(client, ext, text, **more):  # noqa: F811
    r = client.post(f"{API}/ext/chats", json={"text": text, "page": PAGE, **more}, headers=ext)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize(("text", "kind", "web"), [
    ("帮我总结成 3 点", "quick", False),
    ("这篇讲了什么", "quick", False),
    ("翻译成英文", "quick", False),
    ("summarize the planets section, and the vscode part", "quick", False),
    ("搜一下这个工具的官网", "search", True),
    ("What is the latest version?", "search", True),
    ("这对我的平台有什么用？", "think", False),          # the extension's own ready-made questions
    ("从这里想 3 个我能做的点子", "think", False),
    ("这靠谱吗？有什么坑？", "think", False),
    ("How is this useful for my platform?", "think", False),
    ("搜一下同类工具，对比优缺点", "think", True),
    ("深入分析一下这个架构", "deep", False),
    ("深度学习是什么", "quick", False),
    ("看看 https://example.com/why-compare-search", "quick", False),   # an address says nothing
    ("字" * 301, "think", False),
])
def test_the_kind_is_read_off_the_words(text, kind, web):
    got = answer_speed.classify(text)
    assert (got["kind"], got["web"]) == (kind, web)


def test_go_on_is_as_hard_as_what_it_goes_on_with():
    assert answer_speed.classify("继续", "think")["kind"] == "think"
    assert answer_speed.classify("详细说说", "search")["web"] is True
    assert answer_speed.classify("继续")["kind"] == "quick"


@pytest.mark.parametrize(("provider", "fast", "strong"), [("claude_code", "sonnet", "opus"),
                                                          ("codex", "gpt-6.1-terra", "gpt-6.2-sol")])
def test_fast_by_default_and_the_thinking_model_when_it_needs_thinking(client, provider, fast, strong):
    with session_scope() as s:
        agent = s.query(AgentInstance).filter_by(provider_id=provider).first()
        for text, want, model, effort in (
                ("总结一下", "auto", fast, "low"), ("搜一下官网", "auto", fast, "low"),
                ("为什么", "auto", strong, "low"), ("对比优缺点，给个方案", "auto", strong, "medium"),
                ("深入分析", "auto", strong, "high"),
                ("深入分析", "fast", fast, "low"), ("总结一下", "deep", strong, "high")):
            got = answer_speed.route(s, agent, text, want=want)
            assert (got["model"], got["effort"]) == (model, effort), (text, want)
        assert answer_speed.route(s, agent, "为什么", turn="opinion")["model"] == fast
        assert answer_speed.route(s, agent, "总结", turn="summary")["model"] == strong


def test_the_accounts_own_models_and_the_owners_levels_count(client):
    with session_scope() as s:
        agent = s.query(AgentInstance).filter_by(provider_id="codex").first()
        agent.models_json = {"models": [{"value": "gpt-7-sol", "efforts": ["medium", "high"]},
                                        {"value": "gpt-7-luna", "efforts": ["low"]}]}
        # no model on level 2: the next stronger one, with the lowest effort it has
        got = answer_speed.route(s, agent, "总结一下")
        assert (got["model"], got["effort"]) == ("gpt-7-sol", "medium")
        runtime_settings.update(s, {"model_auto_model_levels": {"codex:gpt-7-luna": 2}}, "test")
        s.flush()
        assert answer_speed.route(s, agent, "总结一下")["model"] == "gpt-7-luna"


@pytest.mark.parametrize(("model", "said"), [
    ("claude-sonnet-5-6", "Sonnet 5.6"), ("claude-haiku-5-5-20261001", "Haiku 5.5"), ("opus", "Opus"),
    ("gpt-6.2-sol", "GPT-6.2 Sol"), ("gpt-5.5", "GPT-5.5"), ("mock-chat", "Mock-chat"), ("", "")])
def test_a_model_is_named_as_people_say_it(model, said):
    assert answer_speed.label(model) == said


def test_the_panel_sees_the_choice_at_once_and_the_agent_gets_it(client, ext, used):  # noqa: F811
    _only("claude_code")
    with session_scope() as s:   # the Settings row is for tasks
        for a in s.query(AgentInstance).filter_by(provider_id="claude_code"):
            a.config_json = {**(a.config_json or {}), "model": "fable", "effort": "max"}
    waiting = _chat(client, ext, "帮我总结成 3 点")["messages"][-1]
    assert waiting["status"] == "pending" and waiting["stage"] == "queued"
    assert waiting["route"] == {"kind": "quick", "word": "", "want": "auto", "model": "Sonnet", "strong": False,
                                "own": False, "fallback": False}
    drain()
    assert (used[-1]["model"], used[-1]["effort"], used[-1]["role"]) == ("sonnet", "low", CHAT_ROLE)
    assert used[-1]["context"]["brisk"] and not used[-1]["context"]["web"]

    think = _chat(client, ext, "这靠谱吗？")
    assert think["messages"][-1]["route"]["strong"] and think["messages"][-1]["route"]["word"] == "靠谱"
    drain()
    assert (used[-1]["model"], used[-1]["effort"]) == ("opus", "low") and not used[-1]["context"]["brisk"]
    # a follow-up is looked at on its own
    client.post(f"{API}/ext/items/{think['id']}/messages", json={"text": "搜一下官网"}, headers=ext)
    drain()
    assert used[-1]["model"] == "sonnet" and used[-1]["context"]["web"]
    done = _item(client, ext, think["id"])["messages"][-1]
    assert done["stage"] == "" and done["route"]["kind"] == "search"
    with session_scope() as s:
        data = s.get(ConversationMessage, done["id"]).data
    assert set(data["timing"]) == {"wait", "agent", "first"} and "live" not in data


def test_the_owner_chooses_and_a_model_picked_on_the_platform_wins(client, ext, used):  # noqa: F811
    _only("claude_code")
    chat = _chat(client, ext, "总结一下", speed="deep")
    drain()
    assert (used[-1]["model"], used[-1]["effort"]) == ("opus", "high")
    assert client.post(f"{API}/ext/chats", json={"text": "x", "speed": "max"}, headers=ext).status_code == 422
    r = client.patch(f"{API}/conversations/{chat['id']}", json={"model": "haiku"})
    assert r.status_code == 200, r.text
    client.post(f"{API}/ext/items/{chat['id']}/messages", json={"text": "为什么"}, headers=ext)
    drain()
    assert (used[-1]["model"], used[-1]["effort"]) == ("haiku", "")
    assert _item(client, ext, chat["id"])["messages"][-1]["route"]["own"] is True


def test_a_conversation_on_the_platform_is_as_before(client, project, used):
    client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "为什么"})
    drain()
    assert (used[-1]["model"], used[-1]["effort"]) == ("", "") and "web" not in used[-1]["context"]


def test_again_deeper_and_again_faster(client, ext, used):  # noqa: F811
    _only("claude_code")
    chat = _chat(client, ext, "总结一下")
    url = f"{API}/ext/items/{chat['id']}/again"
    assert client.post(url, json={"speed": "deep"}, headers=ext).status_code == 409   # still answering
    r = client.post(url, json={"speed": "fast"}, headers=ext)
    assert r.status_code == 201, r.text
    assert [m["status"] for m in r.json()["messages"]] == ["done", "pending"]   # the one that waited is gone
    drain()
    r = client.post(url, json={"speed": "deep"}, headers=ext).json()["messages"][-1]
    assert r["route"]["want"] == "deep" and r["route"]["strong"]
    drain()
    assert (used[-1]["model"], used[-1]["effort"], used[-1]["context"]["again"]) == ("opus", "high", "deep")
    assert "more careful answer" in chat_prompt("", used[-1]["context"])
    # only that one answer: the next question is looked at again
    client.post(f"{API}/ext/items/{chat['id']}/messages", json={"text": "翻译成英文"}, headers=ext)
    drain()
    assert used[-1]["model"] == "sonnet" and used[-1]["context"]["again"] == ""


def test_a_model_the_account_does_not_have_is_not_tried_twice(client, ext, used, monkeypatch):  # noqa: F811
    with session_scope() as s:   # one agent only: the second try is its own
        for i, a in enumerate(s.query(AgentInstance).filter_by(provider_id="codex")):
            a.enabled = i == 0
        for a in s.query(AgentInstance).filter(AgentInstance.provider_id != "codex"):
            a.enabled = False
    counted = agent_run._resolve_adapter

    async def refuses(agent, model="", effort=""):
        got = await counted(agent, model, effort)
        if model:
            raise RuntimeError("model not available")
        return got

    monkeypatch.setattr(agent_run, "_resolve_adapter", refuses)
    chat = _chat(client, ext, "总结一下")
    drain()
    last = _item(client, ext, chat["id"])["messages"][-1]
    assert [u["model"] for u in used] == ["gpt-6.1-terra", ""] and last["status"] == "done"
    assert last["route"]["fallback"] is True


def test_a_discussion_uses_fast_turns_and_a_careful_summary(client, ext, used):  # noqa: F811
    r = client.post(f"{API}/ext/brainstorms", json={"text": "这个值得做吗", "page": PAGE, "rounds": 1}, headers=ext)
    assert r.status_code == 201, r.text
    assert {m["route"]["strong"] for m in r.json()["messages"] if m["kind"] == "opinion"} == {False}
    drain()
    fast, strong = {"sonnet", "gpt-6.1-terra"}, {"opus", "gpt-6.2-sol"}
    assert {u["model"] for u in used[:-1]} == fast and used[-1]["model"] in strong
    with session_scope() as s:
        assert not [m for m in s.query(ConversationMessage).all() if "live" in (m.data or {})]


def test_what_it_is_doing_is_said(client):
    from app.api.extension import _progress

    now = datetime.now(UTC)

    def at(status, **data):
        got = _progress({"status": status, "data": data, "created_at": now - timedelta(seconds=9)})
        return got["stage"], got["detail"]

    assert at("pending") == ("queued", "")
    assert at("pending", video_waiting=True, video_stage="先看视频") == ("video", "先看视频")
    assert at("running") == ("think", "")
    assert at("running", live={"text": "", "steps": [{"tool": "WebSearch", "detail": "官网"}]}) == ("search", "官网")
    assert at("running", live={"text": "", "steps": [{"tool": "Read", "detail": "a.md"}]}) == ("read", "a.md")
    assert at("running", live={"text": "写", "steps": []}) == ("write", "")
    assert at("done", timing={"wait": 1, "agent": 2}) == ("", "")


def test_codex_streams_its_answer_and_goes_on_in_the_same_thread(fake_codex):  # noqa: F811
    make, transcript, ws = fake_codex

    async def go(context):
        adapter = make("chat")
        sid = await adapter.start_run(run_id="c", role=CHAT_ROLE, workspace=str(ws), instructions="i",
                                      context={"history": [{"who": "owner", "text": "q"}], **context})
        return sid, await collect(adapter, sid)

    sid, events = run(go({"web": True}))
    _no_violations(transcript)
    assert "".join(e["text"] for e in events if e["type"] == "text_delta") == "答案是四十二。"   # not the aside
    assert next(e for e in events if e["type"] == "answer.result")["reply"] == "答案是四十二。"
    assert next(e for e in events if e["type"] == "session")["session_id"] == sid
    usage = next(e for e in events if e["type"] == "usage")
    assert (usage["input_tokens"], usage["output_tokens"]) == (10, 5)   # this turn, not the thread
    sent = {t["data"]["method"]: t["data"]["params"] for t in transcript()
            if t["kind"] == "in" and "method" in t["data"] and "params" in t["data"]}
    start = sent["thread/start"]
    assert start["sandbox"] == "read-only" and start["ephemeral"] is False
    assert start["config"] == {"web_search": "cached"} and "outputSchema" not in sent["turn/start"]

    run(go({"resume_session": sid}))
    _no_violations(transcript)
    sent = {t["data"]["method"]: t["data"].get("params") for t in transcript()
            if t["kind"] == "in" and "method" in t["data"]}
    assert "thread/start" not in sent and sent["thread/resume"]["threadId"] == sid
    assert sent["thread/resume"]["sandbox"] == "read-only"


def test_a_chat_answer_searches_but_opens_no_address(tmp_path):
    from types import SimpleNamespace

    def tools(role, web):
        sess = SimpleNamespace(role=role, web=web, workspace=str(tmp_path), mode="", network_allowlist=[])
        return ClaudeCodeAdapter({})._options(sess).tools

    assert "WebSearch" in tools(CHAT_ROLE, True) and "WebFetch" not in tools(CHAT_ROLE, True)
    assert "WebSearch" not in tools(CHAT_ROLE, False)
    assert "WebFetch" in tools("answerer", True)   # a brainstorm, as before


def test_an_agent_that_cannot_edit_does_not_work_in_a_conversations_worktree(client, project, monkeypatch):
    from app.adapters.codex import CodexAdapter
    from app.workflows import chat

    async def codex(agent, model="", effort=""):
        return CodexAdapter({}), "codex", ""

    monkeypatch.setattr(agent_run, "_resolve_adapter", codex)
    monkeypatch.setattr(CodexAdapter, "supports_chat_work", False)   # it does since ADR-267; ACP and local do not
    agent = AgentInstance(id="codex-01", display_name="Codex", provider_id="codex")
    with pytest.raises(RuntimeError, match="不能在对话里直接改代码"):
        run(chat._ask(agent, 1, "/tmp", "", {}, chat=True, work={}))
    assert CHAT_WORK_ROLE != CHAT_ROLE


def test_only_the_extension_chat_can_be_asked_again(client, project, ext):  # noqa: F811
    c = client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "hi"}).json()
    assert client.post(f"{API}/ext/items/{c['id']}/again", json={"speed": "fast"}, headers=ext).status_code == 404
    with session_scope() as s:
        assert (s.get(Conversation, c["id"]).options or {}).get("speed") is None
        assert conversations.get(s, c["id"]).kind in ("question", "task")
