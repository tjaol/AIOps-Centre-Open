"""Version 20: export everything about one task as a JSON file (ADR-046)."""

from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.models import TaskEvent
from tests.conftest import drain

API = "/api/v1"


def test_export_has_the_whole_history_and_no_secrets(client, project):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "export me", "acceptance_criteria": ["x"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
        "metadata_json": {"mock_scenario": "reject_once"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    # A secret that slipped into stored data is still masked in the export.
    token = get_settings().admin_token
    with session_scope() as db:
        ev = db.scalars(select(TaskEvent).where(TaskEvent.task_id == tid).order_by(TaskEvent.seq.desc())).first()
        ev.payload = {**ev.payload, "leak": f"curl -H 'Authorization: Bearer {token}'"}

    r = client.get(f"{API}/tasks/{tid}/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert f'filename="task-{tid}-export.json"' in r.headers["content-disposition"]
    assert token not in r.text
    doc = r.json()
    assert doc["format"] == "aiops-task-export/1" and doc["task"]["id"] == tid
    assert doc["task"]["state"] == "completed"
    assert [e["seq"] for e in doc["events"]] == sorted(e["seq"] for e in client.get(f"{API}/tasks/{tid}/events").json())
    assert [r["id"] for r in doc["runs"]] == sorted(r["id"] for r in client.get(f"{API}/tasks/{tid}/runs").json())
    assert any(a["kind"] == "diff" for run in doc["runs"] for a in run["artifacts"])
    assert sorted(v["verdict"] for v in doc["reviews"]) == ["changes_requested", "pass"]
    assert any(f for v in doc["reviews"] for f in v["findings"])
    assert [a["status"] for a in doc["approvals"]] == ["approved"]
    assert doc["usage"] and all(u["source_accuracy"] for u in doc["usage"])
    assert "task.create" in [a["action"] for a in doc["audit"]]


def test_export_unknown_task(client):
    assert client.get(f"{API}/tasks/999999/export").status_code == 404


def test_double_approve_delivers_once(client, project):
    """Spec §14.2: a repeated approval POST must not deliver twice."""
    from app.models import Job
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": "approve twice", "acceptance_criteria": ["x"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01"}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    body = {"target_hash": appr["target_hash"]}
    first = client.post(f"{API}/approvals/{appr['id']}/approve", json=body)
    second = client.post(f"{API}/approvals/{appr['id']}/approve", json=body)
    assert first.status_code == 200, first.text
    assert second.status_code in (200, 409), second.text
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    with session_scope() as db:
        delivers = db.scalars(select(Job).where(Job.task_id == tid, Job.kind == "deliver")).all()
        assert len(delivers) == 1
    merged = [e for e in client.get(f"{API}/tasks/{tid}/events").json() if e["event_type"] == "task.delivered"]
    assert len(merged) == 1
