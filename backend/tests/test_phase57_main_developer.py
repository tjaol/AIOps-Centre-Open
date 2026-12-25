"""Version 57: a main developer (主力开发 Agent) and the model it uses (ADR-164)."""

from app.db import session_scope
from tests.conftest import drain

API = "/api/v1"


def _start(client, project, **extra):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t", **extra,
                                           "metadata_json": {"mock_scenario": "pass", **extra.pop("meta", {})}}
                      ).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _events(client, tid, kind):
    return [e["payload"] for e in client.get(f"{API}/tasks/{tid}/events").json() if e["event_type"] == kind]


def _assigned(client, tid, role="developer"):
    return [p for p in _events(client, tid, "task.assigned") if p["role"] == role]


def test_platform_main_developer_takes_new_tasks(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    assert client.patch(f"{API}/settings", json={"preferred_developer": "claude-02",
                                                 "preferred_developer_model": "opus"}).status_code == 200
    for _ in range(3):   # load balancing would spread these over claude-01 / claude-02 / codex-01
        tid = _start(client, project)
        task = client.get(f"{API}/tasks/{tid}").json()
        assert task["developer_agent_id"] == "claude-02"
        assert task["reviewer_agent_id"].startswith("codex")   # cross-provider review still holds
        assert _assigned(client, tid)[0]["reason"].startswith("preferred")
    status = client.get(f"{API}/agents/main-developer").json()
    assert status == {"agent": "claude-02", "model": "opus", "share": 100, "source": "platform", "available": True,
                      "why": "", "recent": {"main": 3, "total": 3}}


def test_project_setting_overrides_the_platform(client, project):
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-01"})
    r = client.patch(f"{API}/projects/{project['id']}",
                     json={"settings_json": {"preferred_developer": "codex-01", "preferred_developer_model": "gpt-5"}})
    assert r.status_code == 200, r.text
    tid = _start(client, project)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] == "codex-01" and task["reviewer_agent_id"].startswith("claude")
    status = client.get(f"{API}/agents/main-developer", params={"project_id": project["id"]}).json()
    assert status["source"] == "project" and status["model"] == "gpt-5"


def test_a_task_choice_by_hand_still_wins(client, project):
    client.patch(f"{API}/settings", json={"preferred_developer": "codex-01"})
    tid = _start(client, project, developer_agent_id="claude-01")
    assert client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"] == "claude-01"


def test_unavailable_main_developer_falls_back_and_says_why(client, project):
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02"})   # claude-02 starts disabled
    tid = _start(client, project)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] != "claude-02"
    fallback = _events(client, tid, "task.preferred_fallback")
    assert fallback and fallback[0]["preferred"] == "claude-02" and "disabled" in fallback[0]["why"]
    assert "main developer unavailable" in _assigned(client, tid)[0]["reason"]
    status = client.get(f"{API}/agents/main-developer").json()
    assert status["available"] is False and "disabled" in status["why"]


def test_main_developer_that_hit_its_limit_falls_back(client, project):
    from app.models import Task, TaskEvent

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02"})
    with session_scope() as db:
        other = Task(project_id=project["id"], title="earlier", state="blocked")
        db.add(other)
        db.flush()
        db.add(TaskEvent(task_id=other.id, project_id=project["id"], seq=1, event_type="task.provider_limit",
                         payload={"agent_id": "claude-02"}))
    tid = _start(client, project)
    assert client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"] != "claude-02"
    assert "limit" in _events(client, tid, "task.preferred_fallback")[0]["why"]


def test_busy_main_developer_keeps_the_task(client, project):
    from app.models import AgentRun, Task

    client.patch(f"{API}/agents/claude-02", json={"enabled": True, "max_concurrency": 1})
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02"})
    with session_scope() as db:
        other = Task(project_id=project["id"], title="elsewhere", state="running")
        db.add(other)
        db.flush()
        db.add(AgentRun(task_id=other.id, agent_instance_id="claude-02", provider_id="claude_code", role="developer"))
    tid = _start(client, project)
    drain(max_jobs=3)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] == "claude-02" and task["state"] == "queued"
    assert _events(client, tid, "task.rebalanced") == []


def test_model_goes_to_developer_runs_of_the_main_developer_only(client, project):
    from app.models import Task
    from app.services import preferred

    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02", "preferred_developer_model": "opus"})
    with session_scope() as db:
        task = Task(project_id=project["id"], title="x")
        db.add(task)
        db.flush()
        assert preferred.model_for(db, task, "claude-02", "developer") == "opus"
        assert preferred.model_for(db, task, "claude-02", "reviewer") == ""
        assert preferred.model_for(db, task, "claude-01", "developer") == ""
        task.metadata_json = {"developer_model": "sonnet"}   # the task's own model wins
        assert preferred.model_for(db, task, "claude-01", "developer") == "sonnet"
        task.metadata_json = {"developer_model": "x; rm -rf /"}   # malformed: ignored
        assert preferred.model_for(db, task, "claude-02", "developer") == "opus"


def test_adapter_gets_the_model_without_changing_the_agent():
    from app.adapters.registry import get_adapter
    from app.models import AgentInstance

    agent = AgentInstance(id="c", provider_id="claude_code", adapter="claude_code", config_json={"model": "sonnet"})
    assert get_adapter(agent, "opus").config["model"] == "opus"
    assert get_adapter(agent).config["model"] == "sonnet"
    assert agent.config_json == {"model": "sonnet"}


def test_bad_values_are_refused(client, project):
    assert client.patch(f"{API}/settings", json={"preferred_developer_model": "opus; rm -rf /"}).status_code == 422
    assert client.patch(f"{API}/settings", json={"preferred_developer": "a b"}).status_code == 422
    r = client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {"preferred_developer_model": "$(x)"}})
    assert r.status_code == 422


def test_share_gives_the_main_developer_its_percent_of_tasks(client, project):
    """ADR-171: "let Agent B do 80% of the work": 8 of 10 automatic picks, the rest to the others."""
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02", "preferred_developer_share": 80})
    devs = [client.get(f"{API}/tasks/{_start(client, project)}").json()["developer_agent_id"] for _ in range(10)]
    assert devs.count("claude-02") == 8, devs
    status = client.get(f"{API}/agents/main-developer").json()
    assert status["share"] == 80 and status["recent"] == {"main": 8, "total": 10}


def test_share_falls_back_to_the_main_developer_when_nobody_else_can(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/agents/claude-01", json={"enabled": False})
    client.patch(f"{API}/agents/codex-01", json={"capabilities": ["review"]})   # only claude-02 can develop
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-02", "preferred_developer_share": 50})
    devs = [client.get(f"{API}/tasks/{_start(client, project)}").json()["developer_agent_id"] for _ in range(3)]
    assert devs == ["claude-02"] * 3


def test_project_share_overrides_and_is_validated(client, project):
    client.patch(f"{API}/settings", json={"preferred_developer": "claude-01", "preferred_developer_share": 100})
    r = client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {
        "preferred_developer": "codex-01", "preferred_developer_share": 60}})
    assert r.status_code == 200, r.text
    status = client.get(f"{API}/agents/main-developer", params={"project_id": project["id"]}).json()
    assert status["agent"] == "codex-01" and status["share"] == 60
    assert client.patch(f"{API}/settings", json={"preferred_developer_share": 0}).status_code == 422
    assert client.patch(f"{API}/projects/{project['id']}", json={"settings_json": {
        "preferred_developer_share": 150}}).status_code == 422
