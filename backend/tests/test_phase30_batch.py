"""Version 30: the command bar sends a whole batch in one request and one transaction (ADR-070)."""

API = "/api/v1"


def _spec(project, title, **extra):
    meta = {"mock_scenario": "pass", "source": "command"}
    return {"project_id": project["id"], "title": title, "metadata_json": meta, **extra}


def test_batch_creates_and_starts_spread_over_agents(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    r = client.post(f"{API}/tasks/batch", json={"tasks": [_spec(project, f"t{i}") for i in range(3)], "start": True})
    assert r.status_code == 201, r.text
    tasks = r.json()
    assert [t["title"] for t in tasks] == ["t0", "t1", "t2"]
    assert all(t["state"] == "queued" for t in tasks)
    assert sorted(t["developer_agent_id"] for t in tasks) == ["claude-01", "claude-02", "codex-01"]


def test_batch_without_start_leaves_tasks_ready(client, project):
    r = client.post(f"{API}/tasks/batch", json={"tasks": [_spec(project, "a"), _spec(project, "b")]})
    assert r.status_code == 201
    assert {t["state"] for t in r.json()} == {"ready"}


def test_one_bad_task_creates_nothing(client, project):
    bad = _spec(project, "bad", developer_agent_id="no-such-agent")
    r = client.post(f"{API}/tasks/batch", json={"tasks": [_spec(project, "ok"), bad], "start": True})
    assert r.status_code >= 400
    assert client.get(f"{API}/tasks").json() == []


def test_batch_size_is_capped(client, project):
    assert client.post(f"{API}/tasks/batch", json={"tasks": []}).status_code == 422
    many = [_spec(project, f"t{i}") for i in range(51)]
    assert client.post(f"{API}/tasks/batch", json={"tasks": many}).status_code == 422


def test_observer_cannot_send_a_batch(client, project):
    r = client.post(f"{API}/tasks/batch", json={"tasks": [_spec(project, "x")]},
                    headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403
    assert client.get(f"{API}/tasks").json() == []
