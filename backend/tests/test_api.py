from tests.conftest import drain

API = "/api/v1"


def test_auth_required(client):
    r = client.get(f"{API}/projects", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert client.get(f"{API}/health", headers={}).status_code == 200
    assert client.get(f"{API}/settings", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_project_and_task_crud_persists(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t1",
                                          "acceptance_criteria": ["a"], "submit": False})
    assert r.status_code == 201, r.text
    task = r.json()
    assert task["state"] == "draft" and task["version"] == 1
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": 1, "title": "t1b", "state": "ready"})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "t1b" and r.json()["state"] == "ready"
    # stale version is rejected (optimistic lock)
    r = client.patch(f"{API}/tasks/{task['id']}", json={"expected_version": 1, "title": "x"})
    assert r.status_code == 409 and r.json()["code"] == "version_conflict"
    # "refresh the browser": a new request reads the same state from the DB
    r = client.get(f"{API}/tasks", params={"project_id": project["id"]})
    assert [t["title"] for t in r.json()] == ["t1b"]
    events = client.get(f"{API}/tasks/{task['id']}/events").json()
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))


def test_dependency_cycle_rejected_and_unmet_dependency_blocks_start(client, project):
    a = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "a"}).json()
    b = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "b", "depends_on": [a["id"]]}).json()
    r = client.patch(f"{API}/tasks/{a['id']}", json={"expected_version": a["version"], "depends_on": [b["id"]]})
    assert r.status_code == 409 and r.json()["code"] == "dependency_cycle"
    r = client.post(f"{API}/tasks/{b['id']}/start")
    assert r.status_code == 409 and r.json()["code"] == "dependencies_unmet"


def test_cannot_assign_self_or_same_provider_review(client, project):
    t = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()
    r = client.post(f"{API}/tasks/{t['id']}/assign",
                    json={"developer_agent_id": "claude-01", "reviewer_agent_id": "claude-01"})
    assert r.status_code == 409 and r.json()["code"] == "self_review"
    # claude-02 is the seeded "B window" Claude (ADR-061): a second account, still the same provider.
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    r = client.post(f"{API}/tasks/{t['id']}/assign",
                    json={"developer_agent_id": "claude-01", "reviewer_agent_id": "claude-02"})
    assert r.status_code == 409 and r.json()["code"] == "same_provider"


def test_only_one_agent_online_blocks_instead_of_self_review(client, project):
    client.patch(f"{API}/agents/codex-01", json={"enabled": False})
    t = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()
    r = client.post(f"{API}/tasks/{t['id']}/start")
    assert r.status_code == 200
    assert r.json()["state"] == "blocked"
    assert "reviewer unavailable" in r.json()["state_reason"]
    assert drain() == 0


def test_real_adapters_report_unavailable_not_mock(client):
    from app.db import session_scope
    from app.models import AgentInstance

    with session_scope() as s:
        s.add(AgentInstance(id="claude-real", provider_id="claude_code", display_name="real", adapter="claude_code",
                            capabilities=["develop", "review"]))
    r = client.get(f"{API}/agents/claude-real/health")
    assert r.status_code == 200
    assert r.json()["status"] == "unhealthy"
    assert "no credentials" in r.json()["detail"]


def test_settings_view_never_returns_secrets(client, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secret-value-123456")
    r = client.get("/api/v1/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["credentials"]["CLAUDE_CODE_OAUTH_TOKEN"] is True
    assert body["settings"]["real_agent_fallback"] in ("mock", "block")
    assert "secret-value" not in r.text and "admin_token" not in body["settings"]
    assert "database_url" not in body["settings"]


def test_every_endpoint_commits_before_responding():
    """A bare Depends(get_db) commits after the response is sent: create-then-start from a client
    could get 404 (seen in a real-server race test). Endpoints must use deps.DB (scope="function")."""
    import pathlib

    api = pathlib.Path(__file__).resolve().parents[1] / "app" / "api"
    offenders = [p.name for p in api.glob("*.py") if p.name != "deps.py" and "Depends(get_db" in p.read_text()]
    assert offenders == []


def test_task_list_limit_keeps_the_newest(client, project):
    ids = [client.post("/api/v1/tasks", json={"project_id": project["id"], "title": f"t{i}",
                                              "priority": 5 - i % 2}).json()["id"] for i in range(4)]
    got = client.get("/api/v1/tasks", params={"project_id": project["id"], "limit": 2}).json()
    assert sorted(t["id"] for t in got) == ids[2:]
    assert [t["priority"] for t in got] == sorted(t["priority"] for t in got)
