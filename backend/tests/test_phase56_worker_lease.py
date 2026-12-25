"""ADR-157: a worker that lost its job's lease does not overwrite the job; a worker lost on the last attempt
hands the task to its automatic retry like any other platform error."""

from datetime import UTC, datetime

from sqlalchemy import update

from app.db import session_scope
from app.models import AgentRun, Job, Task
from app.workers import queue
from app.workflows.pipeline import mark_job_failed
from tests.conftest import drain, jobs_due

API = "/api/v1"


def _started(client, project):
    t = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "lease",
                                          "metadata_json": {"mock_scenario": "pass"}}).json()
    client.post(f"{API}/tasks/{t['id']}/start")
    return t


def test_late_finish_from_a_worker_that_lost_the_lease_changes_nothing(client, project):
    t = _started(client, project)
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "slow-worker")
        job_id = job.id
        s.execute(update(Job).where(Job.id == job_id).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
    with session_scope() as s:
        assert queue.reap_expired(s) == 1
    with session_scope() as s:
        jobs_due(s)
        assert queue.claim(s, "second-worker").id == job_id
    with session_scope() as s:
        assert queue.finish(s, job_id, "done", worker_id="slow-worker") is False
        assert queue.defer(s, job_id, 5, "busy", worker_id="slow-worker") is False
    mark_job_failed(job_id, "boom", worker_id="slow-worker")
    with session_scope() as s:
        job = s.get(Job, job_id)
        assert job.status == "running" and job.locked_by == "second-worker"
        assert s.get(Task, t["id"]).state == "queued"
    with session_scope() as s:
        assert queue.finish(s, job_id, "done", worker_id="second-worker") is True


def test_worker_lost_on_the_last_attempt_is_retried_automatically(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    t = _started(client, project)
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "dead-worker")
        s.add(AgentRun(task_id=t["id"], job_id=job.id, attempt=job.attempts, agent_instance_id="claude-01",
                       provider_id="claude_code", role="developer", status="running"))
        s.execute(update(Job).where(Job.id == job.id).values(
            attempts=Job.max_attempts, lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
    with session_scope() as s:
        s.execute(update(Task).where(Task.id == t["id"]).values(state="running"))
    with session_scope() as s:
        queue.reap_expired(s)
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "task.auto_retried" in events
    drain()
    assert client.get(f"{API}/tasks/{t['id']}").json()["state"] == "awaiting_approval"


