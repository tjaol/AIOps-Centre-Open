"""Version 25: basic operations that were missing (ADR-129): delete tasks / users / agents, add agents,
edit a paused task's words, and more settings editable in the browser."""

import pytest

from app.config import get_settings
from app.db import session_scope
from app.models import AgentRun, AuditLog, Task
from app.services import limits, runtime_settings
from app.services.tasks import plan_required
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, **extra):
    body = {"project_id": project["id"], "title": "feature", "acceptance_criteria": ["works"],
            "metadata_json": {"mock_scenario": "pass"}, **extra}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


# --------------------------------------------------------------------------- tasks


def test_delete_ready_and_finished_tasks_and_keep_an_audit_copy(client, project):
    ready = _task(client, project)
    assert client.delete(f"{API}/tasks/{ready['id']}").status_code == 200
    assert client.get(f"{API}/tasks/{ready['id']}").status_code == 404

    done = _task(client, project)
    client.post(f"{API}/tasks/{done['id']}/start")
    drain()
    state = client.get(f"{API}/tasks/{done['id']}").json()["state"]
    assert state in ("completed", "awaiting_approval")
    if state == "awaiting_approval":
        client.post(f"{API}/tasks/{done['id']}/cancel")
    r = client.delete(f"{API}/tasks/{done['id']}")
    assert r.status_code == 200, r.text
    with session_scope() as s:
        row = s.query(AuditLog).filter_by(action="task.delete", target_id=str(done["id"])).one()
        assert row.before_json["title"] == "feature"


def test_active_task_and_task_with_waiting_dependents_are_not_deleted(client, project):
    first = _task(client, project)
    second = _task(client, project, depends_on=[first["id"]])
    r = client.delete(f"{API}/tasks/{first['id']}")
    assert r.status_code == 409 and f"#{second['id']}" in r.text

    with session_scope() as s:
        s.get(Task, second["id"]).state = "queued"
    r = client.delete(f"{API}/tasks/{second['id']}")
    assert r.status_code == 409 and "cancel the task first" in r.text

    client.post(f"{API}/tasks/{second['id']}/cancel")
    assert client.delete(f"{API}/tasks/{first['id']}").status_code == 200   # its dependent is cancelled now
    assert client.delete(f"{API}/tasks/{second['id']}").status_code == 200


def test_task_with_a_running_run_is_not_deleted(client, project):
    task = _task(client, project)
    with session_scope() as s:
        s.add(AgentRun(task_id=task["id"], agent_instance_id="claude-01", provider_id="claude_code",
                       role="developer", status="running"))
        s.get(Task, task["id"]).state = "failed"
    r = client.delete(f"{API}/tasks/{task['id']}")
    assert r.status_code == 409 and "still running" in r.text


def test_observer_cannot_delete_a_task(client, project):
    task = _task(client, project)
    r = client.delete(f"{API}/tasks/{task['id']}", headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403


def test_paused_task_words_can_change_but_not_its_plan(client, project):
    task = _task(client, project)
    with session_scope() as s:
        s.get(Task, task["id"]).state = "paused"
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": task["version"], "title": "clearer",
                                                       "description": "more detail", "acceptance_criteria": ["a", "b"]})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "clearer" and r.json()["state"] == "paused"
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": r.json()["version"], "depends_on": []})
    assert r.status_code == 409 and "while paused" in r.text


# --------------------------------------------------------------------------- settings


def test_more_settings_are_editable_and_used(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "require_plan_approval", False)
    r = client.patch(f"{API}/settings", json={
        "require_plan_approval": True, "run_timeout_seconds": 3600, "tool_approval_timeout_seconds": 600,
        "daily_token_limit_claude_code": 5000, "daily_token_limit_codex": 0, "daily_cost_limit_usd": 12.5})
    assert r.status_code == 200, r.text
    view = client.get(f"{API}/settings").json()
    assert view["editable"]["run_timeout_seconds"]["value"] == 3600
    assert "run_timeout_seconds" not in view["settings"]   # no longer shown as .env-only
    with session_scope() as s:
        assert runtime_settings.get(s, "tool_approval_timeout_seconds") == 600
        assert limits.token_limit("claude_code", s) == 5000
        assert limits.usage_last_24h(s, "codex")["cost_limit"] == 12.5
        assert plan_required(Task(metadata_json={}), s) is True
        assert plan_required(Task(metadata_json={"require_plan_approval": False}), s) is False
    assert client.patch(f"{API}/settings", json={"run_timeout_seconds": 5}).status_code == 422
    assert client.patch(f"{API}/settings", json={"daily_cost_limit_usd": -1}).status_code == 422
    # Reset goes back to .env.
    assert client.patch(f"{API}/settings", json={"run_timeout_seconds": None}).status_code == 200
    assert client.get(f"{API}/settings").json()["editable"]["run_timeout_seconds"]["source"] == "env"


# --------------------------------------------------------------------------- agents


def test_add_rename_and_delete_an_agent(client):
    r = client.post(f"{API}/agents", json={"id": "claude-03", "provider_id": "claude_code", "display_name": "Claude C",
                                           "config_json": {"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_C"}})
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["enabled"] is False and a["adapter"] == "mock" and "review" in a["capabilities"]
    assert client.post(f"{API}/agents", json={"id": "claude-03", "provider_id": "claude_code",
                                              "display_name": "dup"}).status_code == 409
    assert client.post(f"{API}/agents", json={"id": "x", "provider_id": "mock", "display_name": "x"}).status_code == 422
    r = client.patch(f"{API}/agents/claude-03", json={"display_name": "Claude C (Max)", "capabilities": ["review"]})
    assert r.status_code == 200
    assert r.json()["display_name"] == "Claude C (Max)" and r.json()["capabilities"] == ["review"]
    assert client.patch(f"{API}/agents/claude-03", json={"display_name": ""}).status_code == 422
    assert client.delete(f"{API}/agents/claude-03").status_code == 204
    assert all(x["id"] != "claude-03" for x in client.get(f"{API}/agents").json())


def test_builtin_or_used_agents_are_kept(client, project):
    r = client.delete(f"{API}/agents/claude-01")
    assert r.status_code == 409 and "switch it off" in r.text
    client.post(f"{API}/agents", json={"id": "codex-02", "provider_id": "codex", "display_name": "Codex 2"})
    task = _task(client, project)
    with session_scope() as s:
        s.add(AgentRun(task_id=task["id"], agent_instance_id="codex-02", provider_id="codex",
                       role="developer", status="succeeded"))
    r = client.delete(f"{API}/agents/codex-02")
    assert r.status_code == 409 and "history" in r.text


# --------------------------------------------------------------------------- users


@pytest.fixture
def multi_user(monkeypatch):
    monkeypatch.setattr(get_settings(), "multi_user_enabled", True)


def test_rename_and_delete_users(client, multi_user):
    r = client.post(f"{API}/users", json={"username": "boss", "role": "admin", "password": "correct horse battery"})
    boss = r.json()
    other = client.post(f"{API}/users", json={"username": "op", "role": "operator",
                                              "password": "correct horse battery"}).json()
    r = client.patch(f"{API}/users/{other['id']}", json={"display_name": "Operator One"})
    assert r.json()["display_name"] == "Operator One"
    # The last enabled admin cannot be removed; nor can you remove yourself.
    r = client.delete(f"{API}/users/{boss['id']}")
    assert r.status_code == 409 and "last enabled admin" in r.text
    token = client.post(f"{API}/auth/login", json={"username": "boss", "password": "correct horse battery"},
                        headers={"Authorization": ""}).json()["token"]
    client.post(f"{API}/users", json={"username": "boss2", "role": "admin", "password": "correct horse battery"})
    r = client.delete(f"{API}/users/{boss['id']}", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409 and "signed in with" in r.text
    assert client.delete(f"{API}/users/{other['id']}").status_code == 204
    assert [u["username"] for u in client.get(f"{API}/users").json()] == ["boss", "boss2"]
