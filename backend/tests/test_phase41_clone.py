"""Version 41: run an order again as a new task (ADR-104)."""

from tests.conftest import drain

API = "/api/v1"


def test_clone_copies_the_order_not_the_history(client, project):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "Add login", "description": "with remember me", "priority": 1,
        "acceptance_criteria": ["works"], "metadata_json": {"mock_scenario": "pass", "challenge": True,
                                                             "source": "command"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    client.post(f"{API}/tasks/{tid}/cancel")
    r = client.post(f"{API}/tasks/{tid}/clone")
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["id"] != tid and new["state"] == "ready" and new["title"] == "Add login" and new["priority"] == 1
    assert new["acceptance_criteria"] == ["works"] and new["developer_agent_id"] is None
    assert new["metadata_json"] == {"mock_scenario": "pass", "challenge": True, "source": "command", "cloned_from": tid}
    assert "task.cloned" in [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    client.post(f"{API}/tasks/{new['id']}/start")
    drain()
    assert client.get(f"{API}/tasks/{new['id']}").json()["state"] == "awaiting_approval"
    assert client.post(f"{API}/tasks/999999/clone").status_code == 404


def test_chain_lists_both_directions(client, project):
    """ADR-113."""
    r = client.post(f"{API}/tasks/batch", json={"chain": True, "tasks": [
        {"project_id": project["id"], "title": t} for t in ("one", "two", "three")]})
    a, b, c = [t["id"] for t in r.json()]
    ch = client.get(f"{API}/tasks/{b}/chain").json()
    assert [x["id"] for x in ch["depends_on"]] == [a] and [x["id"] for x in ch["dependents"]] == [c]
    assert ch["dependents"][0]["auto_start"] is True and ch["depends_on"][0]["state"] == "ready"
    assert client.get(f"{API}/tasks/999999/chain").status_code == 404


def test_priority_can_change_while_queued(client, project):
    """ADR-122: raise a queued task; finished tasks refuse."""
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "later",
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "queued"
    r = client.post(f"{API}/tasks/{tid}/priority", json={"priority": 1})
    assert r.status_code == 200 and r.json()["priority"] == 1
    assert client.post(f"{API}/tasks/{tid}/priority", json={"priority": 9}).status_code == 422
    events = client.get(f"{API}/tasks/{tid}/events").json()
    assert [e["payload"] for e in events if e["event_type"] == "task.priority_changed"] == [{"from": 3, "to": 1}]
    client.post(f"{API}/tasks/{tid}/cancel")
    assert client.post(f"{API}/tasks/{tid}/priority", json={"priority": 2}).status_code == 409
