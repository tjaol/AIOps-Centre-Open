"""Version 36: stop everything from the overview, then carry on (ADR-083)."""

from datetime import UTC, datetime

from app.db import session_scope
from app.services import waiting
from tests.conftest import drain, jobs_due

API = "/api/v1"


def _task(client, project, title, **extra):
    return client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                            "metadata_json": {"mock_scenario": "pass"}, **extra}).json()["id"]


def test_pause_all_and_resume_all(client, project):
    a, b = _task(client, project, "a"), _task(client, project, "b")
    alone = _task(client, project, "paused by hand")
    for t in (a, b, alone):
        client.post(f"{API}/tasks/{t}/start")
    client.post(f"{API}/tasks/{alone}/pause")
    r = client.post(f"{API}/tasks/pause-all")
    assert r.status_code == 200 and r.json()["paused"] == [a, b]
    assert client.get(f"{API}/dashboard").json()["on_hold"] is True
    assert drain() == 0                                    # nothing runs while stopped
    assert {client.get(f"{API}/tasks/{t}").json()["state"] for t in (a, b, alone)} == {"paused"}

    r = client.post(f"{API}/tasks/resume-all")
    assert r.json()["resumed"] == [a, b]
    assert client.get(f"{API}/dashboard").json()["on_hold"] is False
    drain()
    assert client.get(f"{API}/tasks/{a}").json()["state"] == "awaiting_approval"
    assert client.get(f"{API}/tasks/{alone}").json()["state"] == "paused"   # a person paused it: stays


def test_hold_stops_automatic_starts_and_resumes(client, project):
    from app.models import Task

    first = _task(client, project, "first")
    nxt = _task(client, project, "next", depends_on=[first])
    with session_scope() as db:
        t = db.get(Task, nxt)
        t.metadata_json = {**t.metadata_json, "auto_start": True}
        w = db.get(Task, first)
        w.state = "blocked"
        w.state_reason = "provider_limit: test"
        w.metadata_json = {**w.metadata_json, "limit_wait": {"until": "2000-01-01T00:00:00+00:00", "tries": 1}}
    client.post(f"{API}/tasks/pause-all")
    with session_scope() as db:
        assert waiting.resume_waiting(db, datetime.now(UTC)) == []
    client.post(f"{API}/tasks/resume-all")
    with session_scope() as db:
        assert waiting.resume_waiting(db, datetime.now(UTC)) == [first]


def test_observer_cannot_stop_everything(client):
    r = client.post(f"{API}/tasks/pause-all", headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403


def test_urgent_tasks_are_picked_first(client, project):
    from app.db import session_scope
    from app.workers import queue

    def make(title, priority):
        body = {"project_id": project["id"], "title": title, "priority": priority}
        return client.post(f"{API}/tasks", json=body).json()["id"]

    low, urgent = make("low", 5), make("urgent", 1)
    client.post(f"{API}/tasks/{low}/start")
    client.post(f"{API}/tasks/{urgent}/start")
    with session_scope() as db:
        jobs_due(db)
        job = queue.claim(db, "test")
        assert job is not None and job.task_id == urgent


def test_overdue_tasks_need_attention(client, project):
    past = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "late",
                                            "due_at": "2026-01-01T00:00:00Z"}).json()["id"]
    client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "future", "due_at": "2099-01-01T00:00:00Z"})
    items = [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "overdue"]
    assert [(i["task_id"], i["state"]) for i in items] == [(past, "ready")] and items[0]["hours"] > 24
    client.post(f"{API}/tasks/{past}/cancel")
    assert not [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "overdue"]


def test_auto_start_missed_during_the_hold_happens_on_resume(client, project):
    from app.models import Task

    first = _task(client, project, "first")
    nxt = _task(client, project, "next", depends_on=[first])
    client.post(f"{API}/tasks/pause-all")
    with session_scope() as db:                  # first completes while everything is on hold
        db.get(Task, first).state = "completed"
        t = db.get(Task, nxt)
        t.metadata_json = {**t.metadata_json, "auto_start": True}
    assert client.post(f"{API}/tasks/resume-all").json()["resumed"] == [nxt]
    assert client.get(f"{API}/tasks/{nxt}").json()["state"] == "queued"
