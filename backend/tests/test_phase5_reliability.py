"""Version 5: concurrency caps (ADR-028), rate limits and Idempotency-Key (ADR-029)."""

from sqlalchemy import func, select

from app.config import get_settings
from app.db import session_scope
from app.models import AgentInstance, AgentRun, IdempotencyRecord, Task
from app.services.assignment import capacity_block

API = "/api/v1"


def _task(client, project, title="t"):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title, "acceptance_criteria": ["ok"]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _fake_running(task_id: int, agent_id: str) -> None:
    with session_scope() as s:
        agent = s.get(AgentInstance, agent_id)
        s.add(AgentRun(task_id=task_id, agent_instance_id=agent_id, provider_id=agent.provider_id,
                       role="developer", status="running"))


def test_project_and_global_caps(client, project):
    other = client.post(f"{API}/projects", json={"name": "p2"}).json()
    third = client.post(f"{API}/projects", json={"name": "p3"}).json()
    t1, t2 = _task(client, project), _task(client, other)
    client.patch(f"{API}/settings", json={"project_max_active_runs": 1, "global_max_active_runs": 2})
    with session_scope() as s:
        claude = s.get(AgentInstance, "claude-01")
        assert capacity_block(s, claude, project["id"]) is None
    _fake_running(t1, "codex-01")
    with session_scope() as s:
        claude = s.get(AgentInstance, "claude-01")
        assert "project" in capacity_block(s, claude, project["id"])
        assert capacity_block(s, claude, other["id"]) is None
    _fake_running(t2, "codex-01")
    with session_scope() as s:
        claude = s.get(AgentInstance, "claude-01")
        assert "platform" in capacity_block(s, claude, third["id"])
    client.patch(f"{API}/settings", json={"project_max_active_runs": 0, "global_max_active_runs": 0})
    with session_scope() as s:
        claude = s.get(AgentInstance, "claude-01")
        assert capacity_block(s, claude, project["id"]) is None
        # The agent's own cap still applies.
        claude.max_concurrency = 1
    _fake_running(t1, "claude-01")
    with session_scope() as s:
        assert "max concurrency" in capacity_block(s, s.get(AgentInstance, "claude-01"), project["id"])


def test_caps_are_validated(client):
    assert client.patch(f"{API}/settings", json={"project_max_active_runs": 51}).status_code == 422
    assert client.patch(f"{API}/settings", json={"global_max_active_runs": -1}).status_code == 422
    ed = client.get(f"{API}/settings").json()["editable"]
    assert ed["project_max_active_runs"]["value"] == 4 and ed["global_max_active_runs"]["value"] == 6


def test_idempotency_key_runs_a_request_once(client, project):
    body = {"project_id": project["id"], "title": "once", "acceptance_criteria": ["ok"]}
    h = {"Idempotency-Key": "create-once-1"}
    first = client.post(f"{API}/tasks", json=body, headers=h)
    again = client.post(f"{API}/tasks", json=body, headers=h)
    assert first.status_code == again.status_code == 201
    assert first.json()["id"] == again.json()["id"]
    assert again.headers.get("Idempotent-Replay") == "true" and "Idempotent-Replay" not in first.headers
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Task).where(Task.title == "once")) == 1
    # Same key, different body: refused.
    r = client.post(f"{API}/tasks", json={**body, "title": "other"}, headers=h)
    assert r.status_code == 422 and r.json()["code"] == "idempotency_mismatch"
    # Errors are replayed too (the first answer stands), except auth failures.
    tid = first.json()["id"]
    a = client.post(f"{API}/tasks/{tid}/resume", headers={"Idempotency-Key": "k2"})
    b = client.post(f"{API}/tasks/{tid}/resume", headers={"Idempotency-Key": "k2"})
    assert a.status_code == b.status_code and a.json() == b.json()
    bad = client.post(f"{API}/tasks", json=body, headers={"Idempotency-Key": "k3", "Authorization": "Bearer nope"})
    assert bad.status_code == 401
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(IdempotencyRecord)) == 2
    # Without a key nothing is stored and requests run as usual.
    assert client.post(f"{API}/tasks", json=body).json()["id"] != tid


def test_rate_limit_and_failed_login_lockout(client, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_per_minute", 5)
    codes = [client.get(f"{API}/dashboard").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]
    assert client.get(f"{API}/health").status_code == 200  # never limited
    from app.auth import limits

    limits.reset()
    monkeypatch.setattr(s, "rate_limit_per_minute", 0)
    monkeypatch.setattr(s, "auth_failure_limit", 3)
    for _ in range(3):
        assert client.get(f"{API}/dashboard", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get(f"{API}/dashboard")  # right token, but this address is locked out now
    assert r.status_code == 429 and r.json()["code"] == "rate_limited" and r.headers["Retry-After"] == "600"


def test_lockout_is_per_visitor_behind_nginx(client, monkeypatch):
    # Behind nginx all requests share one peer address; one stranger must not lock out the owner.
    from app.auth import limits

    limits.reset()
    # TestClient's peer is "testclient"; pretend it is the nginx container.
    monkeypatch.setattr(limits, "_is_internal", lambda host: True)
    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_per_minute", 0)
    monkeypatch.setattr(s, "auth_failure_limit", 3)
    stranger, owner = {"X-Real-IP": "100.64.0.9"}, {"X-Real-IP": "100.64.0.2"}
    for _ in range(3):
        r = client.get(f"{API}/dashboard", headers={**stranger, "Authorization": "Bearer wrong"})
        assert r.status_code == 401
    assert client.get(f"{API}/dashboard", headers=stranger).status_code == 429
    assert client.get(f"{API}/dashboard", headers=owner).status_code == 200
    limits.reset()
