"""Version 49: result evaluation and self-improvement (ADR-140)."""

from sqlalchemy import select

from app.adapters.prompts import developer_prompt, reviewer_prompt
from app.db import session_scope
from app.models import Lesson, Task, TaskRetro
from app.services import learning
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario, title=None, dev="claude-01", rev="codex-01"):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": title or scenario, "acceptance_criteria": ["x"],
        "developer_agent_id": dev, "reviewer_agent_id": rev, "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _finish(client, tid):
    drain()
    for appr in client.get(f"{API}/approvals", params={"task_id": tid, "status": "pending"}).json():
        client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"


def test_retro_lessons_and_self_review(client, project):
    tid = _task(client, project, "reject_once", title="后端接口: add handler")
    _finish(client, tid)
    retro = client.get(f"{API}/tasks/{tid}/retro").json()
    assert retro["outcome"] == "completed" and retro["rounds"] == 2 and retro["first_pass"] is False
    assert retro["category"] == "backend"
    assert 40 <= retro["score"] < 100
    assert any("第一次提交没通过评审" in x for x in retro["shortfalls"])
    assert any("No validation for missing input" in x for x in retro["lessons"])
    # The reviewer's self-review ran and added a general rule.
    assert retro["reflection_status"] == "done" and "复盘" in retro["reflection"]
    lessons = client.get(f"{API}/learning/lessons", params={"project_id": project["id"]}).json()
    origins = {x["origin"] for x in lessons}
    assert origins == {"review", "reflection"}

    # The next task of the project is told the lessons, and its reviewer sees the same list.
    t2 = _task(client, project, "reject_once", title="another endpoint")
    _finish(client, t2)
    with session_scope() as s:
        task = s.get(Task, t2)
        applied = task.metadata_json["lessons_applied"]
        assert len(applied) == 2
        texts = [s.get(Lesson, i).text for i in applied]
        # The same problem came back: the lesson that covers it is marked as repeated, the rule as helped (none).
        repeated = s.scalar(select(Lesson).where(Lesson.origin == "review"))
        assert repeated.applied == 1 and repeated.repeats == 1 and repeated.hits == 2
    snap = {"id": 1, "title": "t", "acceptance_criteria": [], "lessons": texts}
    assert "Lessons learned from earlier tasks" in developer_prompt("x", {"task": snap})
    assert texts[0] in reviewer_prompt("x", {"task": snap, "diff": ""})


def test_first_pass_task_has_no_self_review_and_full_score(client, project):
    tid = _task(client, project, "pass")
    _finish(client, tid)
    retro = client.get(f"{API}/tasks/{tid}/retro").json()
    assert retro["score"] == 100 and retro["first_pass"] and retro["reflection_status"] == ""
    assert "第一次提交就通过了评审" in retro["went_well"]
    assert client.get(f"{API}/learning/lessons").json() == []


def test_overview_and_manual_lessons(client, project):
    for _ in range(2):
        _finish(client, _task(client, project, "pass", title="页面 button"))
    _finish(client, _task(client, project, "reject_once", title="页面 form"))
    data = client.get(f"{API}/learning/overview", params={"days": 7}).json()
    s = data["summary"]
    assert s["tasks"] == 3 and s["completed"] == 3 and s["first_pass_rate"] == round(2 / 3, 3)
    assert data["simulated_tasks"] == 3
    claude = next(a for a in data["agents"] if a["agent_id"] == "claude-01")
    assert claude["as_developer"]["tasks"] == 3 and claude["by_category"]["frontend"]["tasks"] == 3
    assert data["recommendations"] == []   # only one agent did frontend work: nothing to choose between
    assert len(data["trend"]) == 7 and data["recent"][0]["title"]

    r = client.post(f"{API}/learning/lessons",
                    json={"text": "所有接口都要校验输入并返回 422", "project_id": project["id"]})
    assert r.status_code == 201 and r.json()["origin"] == "manual"
    lid = r.json()["id"]
    assert client.patch(f"{API}/learning/lessons/{lid}", json={"status": "off"}).json()["status"] == "off"
    assert client.patch(f"{API}/learning/lessons/{lid}", json={"status": "bad"}).status_code == 422
    assert client.delete(f"{API}/learning/lessons/{lid}").status_code == 204
    assert client.get(f"{API}/learning/overview", params={"days": 0}).status_code == 422


def test_learning_can_be_turned_off(client, project):
    client.patch(f"{API}/settings", json={"learning_enabled": False})
    tid = _task(client, project, "reject_once")
    _finish(client, tid)
    assert client.get(f"{API}/tasks/{tid}/retro").json() is None
    assert client.get(f"{API}/learning/lessons").json() == []


def test_dispatch_prefers_better_results(client, project):
    """With enough history, the developer with the better results on this kind of task is chosen while it has room."""
    from app.models import AgentInstance

    with session_scope() as s:
        b = s.get(AgentInstance, "claude-02")
        b.enabled, b.health = True, "healthy"
        for i, (agent, fp) in enumerate([("claude-01", True)] * 3 + [("claude-02", False)] * 3):
            t = Task(project_id=project["id"], title=f"api {i}", state="completed")
            s.add(t)
            s.flush()
            s.add(TaskRetro(task_id=t.id, project_id=project["id"], outcome="completed", category="backend",
                            score=100 if fp else 50, rounds=1 if fp else 3, first_pass=fp, developer_agent_id=agent))
    with session_scope() as s:
        fit = learning.developer_fit(s, ["claude-01", "claude-02"], "backend")
    assert fit["claude-01"][0] > fit["claude-02"][0] and fit["claude-01"][1] == 3
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "后端 api endpoint",
                                            "acceptance_criteria": ["x"]}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] == "claude-01"
    events = client.get(f"{API}/tasks/{tid}/events").json()
    reasons = [str(e["payload"].get("reason", "")) for e in events if e["event_type"] == "task.assigned"]
    assert any("best results" in r for r in reasons)


def test_categorize():
    assert learning.categorize(Task(title="写一份市场报告", description="", metadata_json={})) == "docs"
    assert learning.categorize(Task(title="fix css on the 手机 page", description="", metadata_json={})) == "frontend"
    assert learning.categorize(Task(title="something", description="", metadata_json={})) == "general"
    assert learning.categorize(Task(title="build a quick guide", description="", metadata_json={})) == "general"
    assert learning.similarity("No validation for missing input", "no validation of missing input!") >= 0.5
