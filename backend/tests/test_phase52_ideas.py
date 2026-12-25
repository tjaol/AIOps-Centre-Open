"""Daily ideas: nightly round, idea pool, founding the best idea (ADR-149)."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.models import Conversation, ConversationMessage, Task
from app.services import ideas, incubator, runtime_settings

API = "/api/v1"

DEV_ANSWER = """我提三个点子。
```json
{"ideas": [
 {"category": "work", "title": "会议纪要助手", "problem": "会后待办没人跟", "who": "Alex", "mvp": "贴纪要出待办表",
  "platform_fit": "可做成指令框的一个模板", "acceptance": ["贴入纪要后列出待办", "测试通过"], "score": 82},
 {"title": "周报口径检查", "problem": "把计划写成结果", "score": 60},
 {"title": "", "problem": "没有标题的会被丢掉", "score": 99}
]}
```"""
REV_ANSWER = """独立打分如下。
```json
{"scores": [{"n": 1, "score": 76, "risk": "纪要可能含隐私"}, {"n": 2, "score": 30, "risk": "和预演台重复"}]}
```"""


def _answer(conv_id, dev_text=DEV_ANSWER, rev_text=REV_ANSWER):
    with session_scope() as s:
        for m in s.query(ConversationMessage).filter_by(conversation_id=conv_id, author="agent"):
            m.status = "done"
            m.text = dev_text if m.role == "developer" else rev_text


def test_parse_ideas_and_scores():
    assert [i["title"] for i in ideas.parse_ideas(DEV_ANSWER)] == ["会议纪要助手", "周报口径检查"]
    assert ideas.parse_scores(REV_ANSWER) == {1: {"score": 76, "risk": "纪要可能含隐私"},
                                              2: {"score": 30, "risk": "和预演台重复"}}
    assert ideas.parse_ideas("no json here") == []
    assert ideas.parse_scores("```json\n{broken\n```") == {}


def test_round_collects_scores_and_founds_the_best(client):
    r = client.post(f"{API}/incubator/ideas", json={"title": "我的点子", "problem": "自己想的"})
    assert r.status_code == 201 and r.json()["source"] == "owner" and r.json()["score"] is None
    conv_id = client.post(f"{API}/incubator/ideas/round").json()["conversation_id"]
    with session_scope() as s:
        conv = s.get(Conversation, conv_id)
        assert conv.kind == ideas.ROUND_MARK and conv.title.startswith("🌱 今日点子")
        owner = s.query(ConversationMessage).filter_by(conversation_id=conv_id, author="owner").one()
        assert "我的点子" in owner.text   # the owner's idea is put in front of the agents
        assert ideas.tick(s) == {}        # the agents have not answered yet
    _answer(conv_id)
    with session_scope() as s:
        out = ideas.tick(s)
    assert len(out["ideas"]) == 2 and out["proposed"] == [out["ideas"][0]]
    pool = client.get(f"{API}/incubator/ideas").json()
    first = next(i for i in pool["ideas"] if i["title"] == "会议纪要助手")
    assert first["score"] == 79 and first["status"] == "proposed" and first["category"] == "work"
    assert "风险：纪要可能含隐私" in first["notes"]
    second = next(i for i in pool["ideas"] if i["title"] == "周报口径检查")
    assert second["score"] == 45 and second["status"] == "pool" and second["category"] == "platform"
    assert "两家打分相差超过 20 分" in second["notes"]
    # Nothing is founded and no task exists until the owner approves.
    assert client.get(f"{API}/incubator").json()["projects"] == []
    with session_scope() as s:
        assert s.query(Task).count() == 0
        notes = s.query(ConversationMessage).filter_by(conversation_id=conv_id, author="platform").all()
        assert any("2 个点子" in n.text for n in notes)
        assert ideas.tick(s) == {}   # collected once only

    # The owner's 拍板: a project at 立项 with a started goal carrying the brief.
    r = client.post(f"{API}/incubator/ideas/{first['id']}/found")
    assert r.status_code == 201, r.text
    inc = client.get(f"{API}/incubator").json()["projects"]
    assert [(p["name"], p["stage"]) for p in inc] == [("会议纪要助手", "founded")]
    goal = client.get(f"{API}/tasks/{r.json()['goal_task_id']}").json()
    assert goal["metadata_json"]["kind"] == "goal" and "会后待办没人跟" in goal["description"]
    assert goal["state"] != "ready"
    with session_scope() as s:
        assert incubator.tick(s) == [(inc[0]["project_id"], "building")]


def test_bar_and_daily_quota_and_platform_never_founds(client):
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_daily_new": 1}, "admin")
        ideas.add(s, [{"title": "低分", "scores": {"a": 50, "b": 60}}], source="agents")
        assert ideas.propose_best(s) == []   # below 70
        ideas.add(s, [{"title": "高分一", "scores": {"a": 90, "b": 84}},
                      {"title": "高分二", "scores": {"a": 88, "b": 84}}], source="agents")
        assert ideas.propose_best(s) == [2]   # the best one, one per round
        assert ideas.propose_best(s) == [3]   # the next round proposes the next
        for actor in ("platform", "agent:claude-01"):
            try:
                ideas.found(s, 2, actor=actor)
                raise AssertionError("should refuse")
            except Exception as exc:  # noqa: BLE001
                assert "拍板" in str(exc)
    r = client.post(f"{API}/incubator/ideas/2/status", json={"status": "dropped"})
    assert r.json()["status"] == "dropped"


def test_brief_and_recent_orders_go_into_the_round(client):
    r = client.put(f"{API}/incubator/brief", json={"brief": "我每周写周报\n经常要对账"})
    assert r.status_code == 200 and r.json()["brief"].startswith("我每周写周报")
    with session_scope() as s:
        from app.services import conversations as conv_svc
        conv_svc.create(s, project_id=None, text="帮我把周报模板改一下")
    assert "帮我把周报模板改一下" in client.get(f"{API}/incubator/brief").json()["recent_orders"]
    with session_scope() as s:
        prompt = ideas.round_prompt(s, "2026-12-06")
    assert "经常要对账" in prompt and "帮我把周报模板改一下" in prompt and "work" in prompt
    conv_id = client.post(f"{API}/incubator/ideas/round").json()["conversation_id"]
    assert conv_id
    # A round's own prompt is never read back as one of the owner's orders.
    assert all("今日点子" not in o for o in client.get(f"{API}/incubator/brief").json()["recent_orders"])


def test_owner_bonus_drop_and_manual_found(client):
    with session_scope() as s:
        idea = ideas.add(s, [{"title": "主人的", "scores": {"a": 65}}], source="owner")[0]
        assert idea["score"] == 75   # +10 for the owner's own ideas
    r = client.post(f"{API}/incubator/ideas/{idea['id']}/status", json={"status": "dropped"})
    assert r.status_code == 200 and r.json()["status"] == "dropped"
    r = client.post(f"{API}/incubator/ideas/{idea['id']}/found")
    assert r.status_code == 201, r.text
    assert client.post(f"{API}/incubator/ideas/{idea['id']}/found").status_code == 409
    with session_scope() as s:
        assert s.get(Task, r.json()["goal_task_id"]).metadata_json["incubator_idea"] == idea["id"]


def test_nightly_round_runs_once_after_the_time_and_old_ideas_sink(client):
    with session_scope() as s:
        runtime_settings.update(s, {"incubator_ideas_at": "23:00"}, "admin")
        evening = datetime(2026, 12, 6, 22, 59, tzinfo=UTC)
        assert ideas.round_if_due(s, evening) is None
        night = datetime(2026, 12, 6, 23, 1, tzinfo=UTC)
        assert ideas.round_if_due(s, night) is not None
    with session_scope() as s:
        assert ideas.round_if_due(s, night + timedelta(minutes=5)) is None
        ideas.add(s, [{"title": "老点子"}], source="agents")
        assert ideas.sink_old(s, datetime.now(UTC) + timedelta(days=31)) == [1]


def test_observer_cannot_add_ideas(client):
    client.headers["Authorization"] = "Bearer observer-token-1234567"
    assert client.get(f"{API}/incubator/ideas").status_code == 200
    assert client.post(f"{API}/incubator/ideas", json={"title": "x"}).status_code == 403
