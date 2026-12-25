"""Version 39: a person's own notes on a task's timeline (ADR-096)."""

API = "/api/v1"


def test_note_goes_into_the_timeline(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()["id"]
    r = client.post(f"{API}/tasks/{tid}/notes", json={"text": "  明早看一下评审意见  "})
    assert r.status_code == 201, r.text
    assert r.json()["event_type"] == "task.note" and r.json()["payload"]["text"] == "明早看一下评审意见"
    assert r.json()["payload"]["by"]
    events = client.get(f"{API}/tasks/{tid}/events").json()
    assert events[-1]["event_type"] == "task.note" and events[-1]["actor_role"] == "human"


def test_note_is_validated(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()["id"]
    assert client.post(f"{API}/tasks/{tid}/notes", json={"text": ""}).status_code == 422
    assert client.post(f"{API}/tasks/{tid}/notes", json={"text": "x" * 2001}).status_code == 422
    assert client.post(f"{API}/tasks/999999/notes", json={"text": "x"}).status_code == 404
