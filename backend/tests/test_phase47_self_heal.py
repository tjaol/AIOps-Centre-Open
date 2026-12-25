"""Version 47: recoverable errors go back to the agent instead of failing the task (ADR-136)."""

import json

from app.adapters.prompts import developer_prompt
from app.db import session_scope
from app.models import Job, Task
from app.services.redact import REDACTED, redact
from app.workflows import agent_run, pipeline
from app.workflows.common import _task_snapshot
from tests.conftest import drain

API = "/api/v1"


def test_redacting_a_tool_call_keeps_it_valid():
    # The command that broke job #110: a token assignment next to an escaped quote.
    inp = {"command": 'python -c "import os; token = os.environ[\\"GH\\"]; print(1)"', "n": object()}
    out = redact(agent_run._plain(inp), ["x" * 8])
    assert REDACTED in out["command"] and isinstance(out["n"], str)
    json.dumps(out)


def test_a_platform_error_inside_a_run_fails_only_the_run(monkeypatch):
    async def boom(*_a):
        raise json.JSONDecodeError("Expecting ',' delimiter", "{}", 1)

    monkeypatch.setattr(agent_run, "_drive", boom)
    outcome = agent_run._run_adapter(None, 1, 1, "developer", "/tmp", "", {})
    assert outcome.status == "failed" and outcome.error.startswith("platform_error: JSONDecodeError")


def _started(client, project):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def test_a_platform_error_in_a_job_is_queued_again(client, project):
    tid = _started(client, project)
    with session_scope() as s:
        job = s.query(Job).filter_by(task_id=tid, kind="develop").one()
        job.attempts, job.status = 1, "running"
        job_id = job.id
    pipeline.mark_job_failed(job_id, "JSONDecodeError: Expecting ',' delimiter")
    with session_scope() as s:
        job = s.get(Job, job_id)
        assert job.status == "queued" and job.last_error.startswith("retrying")
        assert s.get(Task, tid).state != "failed"
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert "job.retried" in events


def test_after_the_last_attempt_the_task_retries_and_hears_why(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 2})
    tid = _started(client, project)
    with session_scope() as s:
        job = s.query(Job).filter_by(task_id=tid, kind="develop").one()
        job.attempts, job.status = job.max_attempts, "running"
        job_id = job.id
    pipeline.mark_job_failed(job_id, "JSONDecodeError: boom")
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] != "failed" and task["metadata_json"]["auto_retries"] == 1
    assert "boom" in task["metadata_json"]["retry_note"]["error"]
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert "retry_note" not in task["metadata_json"]   # handed to the next developer run once


def test_the_retry_note_reaches_the_prompt_once(client, project):
    tid = _started(client, project)
    with session_scope() as s:
        task = s.get(Task, tid)
        task.metadata_json = {**task.metadata_json,
                              "retry_note": {"kind": "develop", "error": "reviewer did not return valid JSON"}}
        assert "previous_failure" not in _task_snapshot(task, "review")
        snap = _task_snapshot(task, "develop")
        assert "valid JSON" in developer_prompt("dev", {"task": snap})
        assert "previous_failure" not in _task_snapshot(task, "develop")
