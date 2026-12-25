"""Version 25: event and audit logs exportable as JSONL (spec §6, ADR-051)."""

import json

from app.api import runs as runs_api
from app.config import get_settings
from app.db import session_scope
from app.models import TaskEvent
from tests.conftest import drain

API = "/api/v1"


def _lines(r):
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/x-ndjson")
    assert r.headers["content-disposition"].startswith("attachment;")
    return [json.loads(line) for line in r.text.splitlines()]


def _task(client, project, title="t"):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title, "acceptance_criteria": ["x"],
                                            "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    return tid


def test_events_export_is_complete_ordered_filtered_and_redacted(client, project, monkeypatch):
    monkeypatch.setattr(runs_api, "EXPORT_BATCH", 3)  # several batches
    a = _task(client, project, "a")
    b = _task(client, project, "b")
    secret = get_settings().admin_token
    with session_scope() as s:
        s.add(TaskEvent(project_id=project["id"], task_id=a, seq=999, event_type="run.message",
                        payload={"text": f"token is {secret}"}))
    rows = _lines(client.get(f"{API}/events/export.jsonl"))
    ids = [r["event_id"] for r in rows]
    assert ids == sorted(ids) and len(ids) == len(set(ids)) > 6
    assert {r["task_id"] for r in rows} == {a, b}
    assert secret not in json.dumps(rows) and rows[-1]["payload"]["text"].startswith("token is ")
    only_a = _lines(client.get(f"{API}/events/export.jsonl", params={"task_id": a}))
    assert only_a and {r["task_id"] for r in only_a} == {a}
    assert len(only_a) == len([r for r in rows if r["task_id"] == a])
    future = _lines(client.get(f"{API}/events/export.jsonl", params={"since": "2999-01-01T00:00:00Z"}))
    assert future == []
    assert _lines(client.get(f"{API}/events/export.jsonl", params={"project_id": project["id"] + 999})) == []


def test_audit_export_and_admin_only(client, project):
    _task(client, project)
    rows = _lines(client.get(f"{API}/audit/export.jsonl"))
    assert any(r["action"] == "task.create" for r in rows)
    keys = {"audit_id", "actor_id", "action", "target_type", "target_id", "before", "after", "timestamp"}
    assert keys <= set(rows[0])


def test_observer_cannot_export_audit_but_can_export_events(client, project, monkeypatch):
    observer = "observer-token-0123456789"
    monkeypatch.setattr(get_settings(), "observer_token", observer)
    h = {"Authorization": f"Bearer {observer}"}
    assert client.get(f"{API}/audit/export.jsonl", headers=h).status_code == 403
    assert client.get(f"{API}/events/export.jsonl", headers=h).status_code == 200
