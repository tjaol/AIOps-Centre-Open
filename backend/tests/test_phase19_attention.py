"""Version 19: the dashboard's "needs attention" list (ADR-045)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from app.config import get_settings
from app.db import session_scope
from app.models import AgentInstance, AgentRun, Approval, Job, Task
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario="pass"):
    tid = client.post(f"{API}/tasks", json={
        "project_id": project["id"], "title": scenario, "acceptance_criteria": ["x"],
        "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
        "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _kinds(client):
    return [i["kind"] for i in client.get(f"{API}/attention").json()["items"]]


def test_quiet_when_all_is_well(client, project):
    _task(client, project)
    drain()
    assert _kinds(client) == []


def test_lists_what_needs_a_person(client, project, monkeypatch):
    waiting = _task(client, project)          # reaches awaiting_approval
    crashed = _task(client, project, "dev_crash")
    drain()
    old = datetime.now(UTC) - timedelta(hours=30)
    with session_scope() as db:
        db.execute(update(Approval).where(Approval.task_id == waiting).values(created_at=old))
        # A run whose worker vanished: still "running", no heartbeat for half an hour.
        stuck = _task(client, project)
        db.add(AgentRun(task_id=stuck, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                        status="running", started_at=old, last_heartbeat_at=datetime.now(UTC) - timedelta(minutes=30)))
        db.execute(update(AgentInstance).where(AgentInstance.id == "codex-01")
                   .values(health="unhealthy", health_detail="codex not logged in"))
        db.add(Job(kind="develop", task_id=crashed, dedupe_key="x-failed", status="failed", attempts=3,
                   last_error="worker lost the lease 3 times"))
    monkeypatch.setattr(get_settings(), "daily_token_limit_claude_code", 1)  # 0 used, limit 1: not near

    items = client.get(f"{API}/attention").json()["items"]
    kinds = [i["kind"] for i in items]
    assert {"stale_run", "old_approval", "agent_unhealthy", "job_failed"} <= set(kinds), kinds
    assert ("task_failed" in kinds) or ("task_blocked" in kinds)
    assert "usage_limit" not in kinds
    # Errors come before warnings.
    sev = [i["severity"] for i in items]
    assert sev == sorted(sev, key=lambda s: s != "error")
    stale = next(i for i in items if i["kind"] == "stale_run")
    assert stale["task_id"] == stuck and stale["minutes"] >= 29
    appr = next(i for i in items if i["kind"] == "old_approval")
    assert appr["task_id"] == waiting and appr["hours"] >= 29 and appr["category"] == "final"


def test_usage_near_limit(client, project, monkeypatch):
    from app.models import UsageRecord
    with session_scope() as db:
        tid = _task(client, project)
        run = AgentRun(task_id=tid, agent_instance_id="claude-01", provider_id="claude_code", role="developer",
                       status="succeeded")
        db.add(run)
        db.flush()
        db.add(UsageRecord(run_id=run.id, project_id=project["id"], provider="claude_code",
                           input_tokens=850, output_tokens=0, source_accuracy="reported"))
    monkeypatch.setattr(get_settings(), "daily_token_limit_claude_code", 1000)
    item = next(i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "usage_limit")
    assert item == {"kind": "usage_limit", "severity": "warning", "provider": "claude_code", "unit": "tokens",
                    "used": 850, "limit": 1000}
    monkeypatch.setattr(get_settings(), "daily_token_limit_claude_code", 800)
    item = next(i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "usage_limit")
    assert item["severity"] == "error"


def test_a_failed_job_is_forgotten_once_the_task_moved_on(client, project):
    # ADR-137: #11's job failed, a retry then finished the task; the old alert must not stay up.
    tid = _task(client, project)
    drain()
    with session_scope() as db:
        db.add(Job(kind="develop", task_id=tid, dedupe_key="old-failed", status="failed", attempts=1,
                   last_error="JSONDecodeError: Expecting ',' delimiter"))
    assert "job_failed" in _kinds(client)
    with session_scope() as db:
        db.add(Job(kind="review", task_id=tid, dedupe_key="later-done", status="done", attempts=1))
    assert "job_failed" not in _kinds(client)


def test_stopped_at_does_not_move_when_the_task_is_only_edited(client, project):
    """ADR-259: an alert the owner has seen must not come back because someone changed the task's priority."""
    tid = _task(client, project, "dev_crash")
    drain()

    def item():
        return next(i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "task_failed")
    before = item()
    with session_scope() as db:
        db.execute(update(Task).where(Task.id == tid).values(updated_at=datetime.now(UTC) + timedelta(minutes=5)))
    after = item()
    assert after["since"] != before["since"] and after["stopped_at"] == before["stopped_at"]


def test_an_approval_an_agent_is_deciding_says_so(client, project):
    _task(client, project)
    drain()
    appr = client.get(f"{API}/approvals?status=pending").json()[0]
    assert appr["delegated"] is False
    with session_scope() as db:
        job = Job(kind="delegate", task_id=appr["task_id"], payload={}, dedupe_key=f"delegate:{appr['id']}")
        db.add(job)
    assert client.get(f"{API}/approvals?status=pending").json()[0]["delegated"] is True
    with session_scope() as db:
        db.execute(update(Job).where(Job.kind == "delegate").values(status="done"))
    assert client.get(f"{API}/approvals?status=pending").json()[0]["delegated"] is False
