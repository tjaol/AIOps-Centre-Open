"""Version 31: tasks that start by themselves when their dependencies complete (ADR-071)."""

from tests.conftest import drain

API = "/api/v1"


def _spec(project, title, **meta):
    return {"project_id": project["id"], "title": title, "metadata_json": {"mock_scenario": "pass", **meta}}


def _approve_final(client, tid):
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    assert len(appr) == 1 and appr[0]["category"] == "final", appr
    r = client.post(f"{API}/approvals/{appr[0]['id']}/approve", json={"target_hash": appr[0]["target_hash"]})
    assert r.status_code == 200, r.text
    drain()


def _state(client, tid):
    return client.get(f"{API}/tasks/{tid}").json()["state"]


def test_chained_batch_runs_one_after_another(client, project):
    r = client.post(f"{API}/tasks/batch", json={"tasks": [_spec(project, f"s{i}") for i in range(3)],
                                                "start": True, "chain": True})
    assert r.status_code == 201, r.text
    a, b, c = r.json()
    assert a["depends_on"] == [] and b["depends_on"] == [a["id"]] and c["depends_on"] == [b["id"]]
    assert [t["state"] for t in (a, b, c)] == ["queued", "ready", "ready"]
    assert b["metadata_json"]["auto_start"] is True and "auto_start" not in a["metadata_json"]
    drain()
    assert [_state(client, t["id"]) for t in (a, b, c)] == ["awaiting_approval", "ready", "ready"]
    _approve_final(client, a["id"])          # a merged -> b starts by itself, c still waits
    assert _state(client, a["id"]) == "completed"
    assert _state(client, b["id"]) == "awaiting_approval"
    assert _state(client, c["id"]) == "ready"
    ev = [e["event_type"] for e in client.get(f"{API}/tasks/{b['id']}/events").json()]
    assert "task.waiting_for_dependencies" in ev and "task.auto_started" in ev
    _approve_final(client, b["id"])
    assert _state(client, c["id"]) == "awaiting_approval"


def test_without_auto_start_a_dependent_still_waits_for_a_click(client, project):
    a = client.post(f"{API}/tasks", json=_spec(project, "a")).json()
    b = client.post(f"{API}/tasks", json={**_spec(project, "b"), "depends_on": [a["id"]]}).json()
    assert client.post(f"{API}/tasks/{b['id']}/start").status_code == 409
    client.post(f"{API}/tasks/{a['id']}/start")
    drain()
    _approve_final(client, a["id"])
    assert _state(client, b["id"]) == "ready"


def test_a_dependent_that_cannot_start_does_not_undo_the_merge(client, project):
    a = client.post(f"{API}/tasks", json=_spec(project, "a")).json()
    b = client.post(f"{API}/tasks", json={**_spec(project, "b", auto_start=True), "depends_on": [a["id"]]}).json()
    client.post(f"{API}/tasks/{a['id']}/start")
    drain()
    for agent in ("claude-01", "codex-01"):       # nobody left to develop b
        client.patch(f"{API}/agents/{agent}", json={"enabled": False})
    _approve_final(client, a["id"])
    assert _state(client, a["id"]) == "completed"
    assert _state(client, b["id"]) == "blocked"


def test_auto_start_goal_starts_its_subtasks_in_order(client, project):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "Add a calculator",
                                         "metadata_json": {"kind": "goal", "mock_scenario": "pass",
                                                           "auto_start": True, "challenge": True}})
    gid = r.json()["id"]
    client.post(f"{API}/tasks/{gid}/start")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": gid}).json()[0]
    assert appr["category"] == "breakdown"
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    ids = client.get(f"{API}/tasks/{gid}").json()["metadata_json"]["subtask_ids"]
    subs = [client.get(f"{API}/tasks/{i}").json() for i in ids]
    assert [s["state"] for s in subs] == ["queued", "ready", "ready"]
    assert all(s["metadata_json"].get("auto_start") and s["metadata_json"].get("challenge") for s in subs)


def test_attention_names_a_chain_that_will_never_start(client, project):
    a = client.post(f"{API}/tasks", json=_spec(project, "a")).json()
    b = client.post(f"{API}/tasks", json={**_spec(project, "b", auto_start=True), "depends_on": [a["id"]]}).json()
    plain = client.post(f"{API}/tasks", json={**_spec(project, "c"), "depends_on": [a["id"]]}).json()
    kinds = lambda: [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "chain_stuck"]  # noqa: E731
    assert kinds() == []
    assert client.post(f"{API}/tasks/{a['id']}/cancel").status_code == 200
    items = kinds()
    assert [(i["task_id"], i["blocked_by"], i["blocked_state"]) for i in items] == [(b["id"], a["id"], "cancelled")]
    assert plain["id"] not in [i["task_id"] for i in items]
