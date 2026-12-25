"""ADR-194: "同意，直接做" as a follow-up on a 今日点子 round founds the idea, like 点子池 → 批准立项."""

from app.db import session_scope
from app.models import ConversationMessage, Task
from app.services import ideas, runtime_settings
from tests.test_phase52_ideas import _answer

API = "/api/v1"


def _round(client):
    conv_id = client.post(f"{API}/incubator/ideas/round").json()["conversation_id"]
    _answer(conv_id)
    with session_scope() as s:
        ideas.tick(s)
    return conv_id


def _platform_says(conv_id):
    with session_scope() as s:
        return [m.text for m in s.query(ConversationMessage).filter_by(conversation_id=conv_id, author="platform")
                .order_by(ConversationMessage.id)]


def _pending_agents(conv_id):
    with session_scope() as s:
        return s.query(ConversationMessage).filter_by(conversation_id=conv_id, author="agent",
                                                      status="pending").count()


def test_consent_words():
    assert ideas.consent("同意，直接做")
    assert ideas.consent("可以") and ideas.consent("批准 1 号") and ideas.consent("go ahead")
    assert not ideas.consent("不同意") and not ideas.consent("先不要做") and not ideas.consent("这个点子风险大吗？")


def test_yes_founds_the_proposed_idea_and_says_where(client):
    conv_id = _round(client)
    r = client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "同意，直接做"})
    assert r.status_code == 201, r.text
    said = _platform_says(conv_id)[-1]
    assert "已按你的同意立项 1 个" in said and "会议纪要助手" in said and "孵化" in said
    inc = client.get(f"{API}/incubator").json()["projects"]
    assert [(p["name"], p["stage"]) for p in inc] == [("会议纪要助手", "founded")]
    with session_scope() as s:
        goal = s.query(Task).filter(Task.metadata_json["kind"].astext == "goal").one()
        assert goal.metadata_json["conversation_id"] == conv_id   # its progress shows in this conversation
    assert _pending_agents(conv_id) == 0   # a yes costs no agent reply
    # Said again: already founded, nothing new
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "同意"})
    assert "之前已经立项" in _platform_says(conv_id)[-1]
    assert len(client.get(f"{API}/incubator").json()["projects"]) == 1


def test_numbers_pick_ideas_of_the_round(client):
    conv_id = _round(client)
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "同意 2 号，直接做"})
    names = [p["name"] for p in client.get(f"{API}/incubator").json()["projects"]]
    assert names == ["周报口径检查"]   # round order: 2 = the second idea (any score: his call)


def test_cap_is_explained_and_questions_still_go_to_agents(client):
    conv_id = _round(client)
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_max_active": 0}, "admin")
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "1 号风险大吗？"})
    assert _pending_agents(conv_id) >= 1   # not a yes: answered as before
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_max_active": 1}, "admin")
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "同意 1 号"})
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "也同意 2 号"})
    said = _platform_says(conv_id)[-1]
    assert "没有立项" in said and "上限" in said and "冻结或归档" in said


def test_yes_on_an_ordinary_conversation_is_just_a_follow_up(client):
    r = client.post(f"{API}/conversations", json={"text": "现在有几个 Agent 在线？"})
    conv_id = r.json()["id"]
    client.post(f"{API}/conversations/{conv_id}/messages", json={"text": "同意，直接做"})
    assert client.get(f"{API}/incubator").json()["projects"] == []
    assert _pending_agents(conv_id) >= 1
