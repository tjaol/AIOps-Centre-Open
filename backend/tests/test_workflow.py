"""End-to-end Mock workflows (spec §14)."""

from datetime import UTC, datetime

from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.models import AgentRun, Job, Project, Review
from app.services import gitrepo
from tests.conftest import drain, jobs_due

API = "/api/v1"


def _create(client, project, **kw):
    body = {"project_id": project["id"], "title": kw.pop("title", "feature"),
            "acceptance_criteria": ["works", "tested"], **kw}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _task(client, tid):
    return client.get(f"{API}/tasks/{tid}").json()


def _pending_approval(client, tid):
    items = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    assert len(items) == 1, items
    return items[0]


def test_both_directions_with_dynamic_assignment_rework_and_approval(client, project):
    a = _create(client, project, title="Task A")
    b = _create(client, project, title="Task B")
    for t in (a, b):
        r = client.post(f"{API}/tasks/{t['id']}/start")
        assert r.json()["state"] == "queued"
    a, b = _task(client, a["id"]), _task(client, b["id"])
    # Scheduler picked opposite directions and never the same provider for dev and review.
    assert {a["developer_agent_id"], b["developer_agent_id"]} == {"claude-01", "codex-01"}
    assert a["developer_agent_id"] == b["reviewer_agent_id"] and b["developer_agent_id"] == a["reviewer_agent_id"]

    drain()
    for t in (a, b):
        task = _task(client, t["id"])
        assert task["state"] == "awaiting_approval", task
        assert task["review_cycle"] == 2
        reviews = client.get(f"{API}/reviews", params={"task_id": t["id"]}).json()
        assert [r["verdict"] for r in sorted(reviews, key=lambda r: r["id"])] == ["changes_requested", "pass"]
        first, second = sorted(reviews, key=lambda r: r["id"])
        assert first["findings"] and first["findings"][0]["severity"] == "major"
        assert first["reviewed_commit_sha"] != second["reviewed_commit_sha"]  # re-review on a new commit
        for r in reviews:
            assert r["reviewer_agent_id"] != r["developer_agent_id"]
        assert all(r["task_title"] == task["title"] and r["project_id"] == project["id"] for r in reviews)
        runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
        assert [r["role"] for r in runs] == ["developer", "reviewer", "developer", "reviewer"]
        # rework goes back to the original developer
        assert runs[0]["agent_instance_id"] == runs[2]["agent_instance_id"] == task["developer_agent_id"]
        arts = client.get(f"{API}/runs/{runs[2]['id']}/artifacts").json()
        kinds = {x["kind"] for x in arts}
        assert kinds == {"diff", "test_report"}
        diff = next(x for x in arts if x["kind"] == "diff")["content"]
        assert "raise ValueError" in diff

        appr = _pending_approval(client, t["id"])
        r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
        assert r.status_code == 200 and r.json()["status"] == "approved"
        # duplicate POST is idempotent and does not enqueue a second delivery
        r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
        assert r.status_code == 200
    drain()
    for t in (a, b):
        task = _task(client, t["id"])
        assert task["state"] == "completed", task
        events = client.get(f"{API}/tasks/{t['id']}/events").json()
        assert sum(1 for e in events if e["event_type"] == "task.delivered") == 1
    with session_scope() as s:
        assert s.scalar(select(Job).where(Job.kind == "deliver").limit(1)) is not None
        assert len(s.scalars(select(Job).where(Job.kind == "deliver")).all()) == 2
    # Both features are merged into main of the platform repo.
    log = gitrepo.git(gitrepo.repo_path(project["id"]), "log", "--oneline", "main")
    assert log.count("Merge task") == 2


def test_max_cycles_escalates_to_human(client, project):
    t = _create(client, project, max_review_cycles=2, metadata_json={"mock_scenario": "always_reject"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    task = _task(client, t["id"])
    assert task["state"] == "blocked" and "escalated" in task["state_reason"]
    with session_scope() as s:
        assert len(s.scalars(select(Review).where(Review.task_id == t["id"])).all()) == 2
    appr = _pending_approval(client, t["id"])
    assert appr["category"] == "escalation"
    # human rejects -> task cancelled, no more automatic loops
    r = client.post(f"{API}/approvals/{appr['id']}/reject", json={"reason": "stop"})
    assert r.status_code == 200
    assert _task(client, t["id"])["state"] == "cancelled"
    assert drain() == 0


def test_failing_tests_never_pass_review(client, project):
    t = _create(client, project, metadata_json={"mock_scenario": "break_tests"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    reviews = sorted(client.get(f"{API}/reviews", params={"task_id": t["id"]}).json(), key=lambda r: r["id"])
    assert reviews[0]["tests_passed"] is False and reviews[0]["verdict"] == "changes_requested"
    assert reviews[-1]["tests_passed"] is True and reviews[-1]["verdict"] == "pass"


def test_agent_crash_fails_task_visibly_and_retry_works(client, project):
    t = _create(client, project, metadata_json={"mock_scenario": "dev_crash"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    task = _task(client, t["id"])
    assert task["state"] == "failed" and "simulated agent crash" in task["state_reason"]
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert runs[0]["status"] == "failed"
    # fix the scenario and retry
    with session_scope() as s:
        from app.models import Task

        row = s.get(Task, t["id"])
        row.metadata_json = {"mock_scenario": "pass"}
    r = client.post(f"{API}/tasks/{t['id']}/retry")
    assert r.status_code == 200 and r.json()["state"] == "queued"
    drain()
    assert _task(client, t["id"])["state"] == "awaiting_approval"


def test_timeout_marks_run_failed(client, project, monkeypatch):
    monkeypatch.setattr(get_settings(), "run_timeout_seconds", 3)   # the agent hangs until it, however long it is
    t = _create(client, project, metadata_json={"mock_scenario": "dev_timeout"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    task = _task(client, t["id"])
    assert task["state"] == "failed" and "timeout" in task["state_reason"]


def test_approval_superseded_when_change_differs(client, project):
    t = _create(client, project, metadata_json={"mock_scenario": "pass"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    appr = _pending_approval(client, t["id"])
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": "0" * 64})
    assert r.status_code == 409 and r.json()["code"] == "target_mismatch"
    # Simulate the change being modified after the approval request: a new commit on the run branch.
    with session_scope() as s:
        run = s.scalar(select(AgentRun).where(AgentRun.task_id == t["id"], AgentRun.role == "developer"))
        repo = gitrepo.repo_path(project["id"])
        wt = gitrepo.create_worktree(s.get(Project, project["id"]), 9999, "tamper", run.commit_sha)
        (wt / "evil.py").write_text("x = 1\n")
        run.commit_sha = gitrepo.commit_all(wt, "tamper")
        assert repo.exists()
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 409 and r.json()["code"] == "approval_superseded"
    assert client.get(f"{API}/approvals", params={"task_id": t["id"]}).json()[0]["status"] == "superseded"


def test_human_rejects_final_with_rework(client, project):
    t = _create(client, project, metadata_json={"mock_scenario": "pass"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    appr = _pending_approval(client, t["id"])
    r = client.post(f"{API}/approvals/{appr['id']}/reject", json={"reason": "rename it", "rework": True})
    assert r.status_code == 200
    assert _task(client, t["id"])["state"] == "rework"
    drain()
    task = _task(client, t["id"])
    assert task["state"] == "awaiting_approval" and task["review_cycle"] == 2
    new = _pending_approval(client, t["id"])
    assert new["id"] != appr["id"]


def test_cancel_and_pause(client, project):
    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    r = client.post(f"{API}/tasks/{t['id']}/pause")
    assert r.json()["state"] == "paused"
    assert drain() == 0  # held jobs are not executed
    r = client.post(f"{API}/tasks/{t['id']}/resume")
    assert r.json()["state"] == "queued"
    r = client.post(f"{API}/tasks/{t['id']}/cancel")
    assert r.json()["state"] == "cancelled"
    assert drain() == 0
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "task.state_changed" in events


def test_cancel_during_run_reaches_the_agent(client, project, monkeypatch):
    """Cancelling while the developer streams makes the platform call adapter.cancel_run."""
    from app.adapters import mock

    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    original = mock.MockAgentAdapter._develop
    cancelled = {}

    async def develop_then_cancel(self, state):
        first = True
        async for ev in original(self, state):
            yield ev
            if first:
                first = False
                client.post(f"{API}/tasks/{t['id']}/cancel")

    orig_cancel = mock.MockAgentAdapter.cancel_run

    async def spy_cancel(self, session_id):
        cancelled["id"] = session_id
        await orig_cancel(self, session_id)

    monkeypatch.setattr(mock.MockAgentAdapter, "_develop", develop_then_cancel)
    monkeypatch.setattr(mock.MockAgentAdapter, "cancel_run", spy_cancel)
    drain()
    assert cancelled.get("id", "").startswith("mock-")
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert runs[0]["status"] == "cancelled"
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "run.cancel_requested" in events
    assert _task(client, t["id"])["state"] == "cancelled"


def test_worker_crash_recovery_starts_new_run(client, project):
    """A job whose lease expired is requeued; the stale run is marked failed and a new run starts."""
    from sqlalchemy import update

    from app.workers import queue

    t = _create(client, project, metadata_json={"mock_scenario": "pass"})
    client.post(f"{API}/tasks/{t['id']}/start")
    # Simulate a worker that claimed the job, created a run, then died.
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "dead-worker")
        s.add(AgentRun(task_id=t["id"], job_id=job.id, attempt=job.attempts, agent_instance_id="claude-01",
                       provider_id="claude_code", role="developer", status="running"))
        expired = datetime(2000, 1, 1, tzinfo=UTC)
        s.execute(update(Job).where(Job.id == job.id).values(lease_expires_at=expired))
    drain()
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert runs[0]["status"] == "failed" and "worker_lost" in runs[0]["error"]
    assert runs[1]["role"] == "developer" and runs[1]["status"] == "succeeded" and runs[1]["attempt"] == 2
    assert _task(client, t["id"])["state"] == "awaiting_approval"


def test_duplicate_queue_message_is_ignored(client, project):
    from app.workers import queue

    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.task_id == t["id"]))
        assert queue.enqueue(s, kind="develop", task_id=t["id"], dedupe_key=job.dedupe_key, payload={}) is False
    # starting twice does not enqueue twice
    client.post(f"{API}/tasks/{t['id']}/start")
    with session_scope() as s:
        assert len(s.scalars(select(Job).where(Job.task_id == t["id"])).all()) == 1


def test_events_backfill_after_seq_and_secrets_redacted(client, project):
    t = _create(client, project, title="uses token sk-ant-abcdefghijklmnopqrstuvwxyz",
                metadata_json={"mock_scenario": "pass"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    all_events = client.get(f"{API}/runs/{runs[0]['id']}/events").json()
    assert len(all_events) > 3
    cut = all_events[2]["seq"]
    later = client.get(f"{API}/runs/{runs[0]['id']}/events", params={"after_seq": cut}).json()
    assert [e["seq"] for e in later] == [e["seq"] for e in all_events if e["seq"] > cut]
    every = client.get(f"{API}/events", params={"project_id": project["id"]}).json()
    assert "sk-ant-abcdefghij" not in str(every)
    arts = client.get(f"{API}/runs/{runs[0]['id']}/artifacts").json()
    assert "sk-ant-abcdefghij" not in str(arts)


def test_websocket_streams_and_resumes_from_cursor(client, project):
    t = _create(client, project)
    events = client.get(f"{API}/events", params={"project_id": project["id"]}).json()
    assert events
    with client.websocket_connect(f"{API}/ws/projects/{project['id']}?token=test-token-123456&after_id=0") as ws:
        first = ws.receive_json()
        assert first["event_id"] == events[0]["event_id"]
    last = events[-1]["event_id"]
    client.post(f"{API}/tasks/{t['id']}/start")
    with client.websocket_connect(
        f"{API}/ws/projects/{project['id']}?token=test-token-123456&after_id={last}"
    ) as ws:
        nxt = ws.receive_json()
        assert nxt["event_id"] > last


def test_usage_reports_simulated_not_fabricated(client, project):
    t = _create(client, project, metadata_json={"mock_scenario": "pass"})
    client.post(f"{API}/tasks/{t['id']}/start")
    drain()
    rows = client.get(f"{API}/usage", params={"project_id": project["id"]}).json()["rows"]
    assert rows and all(r["source_accuracy"] == "simulated" for r in rows)
    assert all(r["estimated_cost"] is None for r in rows)


def test_review_centre_filters(client, project):
    task = _create(client, project, title="Filter me")
    client.post(f"{API}/tasks/{task['id']}/start")
    drain()
    everything = client.get(f"{API}/reviews").json()
    assert {r["verdict"] for r in everything} == {"changes_requested", "pass"}
    passed = client.get(f"{API}/reviews", params={"verdict": "pass"}).json()
    assert passed and all(r["verdict"] == "pass" for r in passed)
    reviewer = everything[0]["reviewer_agent_id"]
    by_reviewer = client.get(f"{API}/reviews", params={"reviewer_agent_id": reviewer}).json()
    assert by_reviewer and all(r["reviewer_agent_id"] == reviewer for r in by_reviewer)
    assert len(client.get(f"{API}/reviews", params={"project_id": project["id"]}).json()) == len(everything)
    assert client.get(f"{API}/reviews", params={"project_id": project["id"] + 999}).json() == []


def _pause_after_first_event(monkeypatch, client, tid, method):
    """Pause the task while the given Mock method is streaming (i.e. mid-run)."""
    from app.adapters import mock

    original = getattr(mock.MockAgentAdapter, method)
    fired = {}

    async def wrapped(self, state):
        async for ev in original(self, state):
            yield ev
            if not fired:
                fired["x"] = True
                r = client.post(f"{API}/tasks/{tid}/pause")
                assert r.status_code == 200, r.text

    monkeypatch.setattr(mock.MockAgentAdapter, method, wrapped)
    return lambda: monkeypatch.setattr(mock.MockAgentAdapter, method, original)


def test_pause_running_developer_stops_the_agent_and_resume_redoes_the_step(client, project, monkeypatch):
    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    restore = _pause_after_first_event(monkeypatch, client, t["id"], "_develop")
    drain()
    restore()
    task = _task(client, t["id"])
    assert task["state"] == "paused"
    assert task["metadata_json"]["paused_resume"]["kind"] == "develop"
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert [(r["role"], r["status"]) for r in runs] == [("developer", "cancelled")]
    events = [e["event_type"] for e in client.get(f"{API}/tasks/{t['id']}/events").json()]
    assert "run.cancel_requested" in events and "task.pause_point" in events
    r = client.post(f"{API}/tasks/{t['id']}/resume")
    assert r.status_code == 200 and r.json()["state"] == "queued"
    drain()
    task = _task(client, t["id"])
    assert task["state"] == "awaiting_approval", task
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert runs[0]["status"] == "cancelled" and all(r["status"] == "succeeded" for r in runs[1:])


def test_pause_during_review_resumes_with_the_review(client, project, monkeypatch):
    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    restore = _pause_after_first_event(monkeypatch, client, t["id"], "_review")
    drain()
    restore()
    task = _task(client, t["id"])
    assert task["state"] == "paused" and task["metadata_json"]["paused_resume"]["kind"] == "review"
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    assert [(r["role"], r["status"]) for r in runs] == [("developer", "succeeded"), ("reviewer", "cancelled")]
    assert client.post(f"{API}/tasks/{t['id']}/resume").json()["state"] == "reviewing"
    drain()
    assert _task(client, t["id"])["state"] == "awaiting_approval"
    runs = client.get(f"{API}/tasks/{t['id']}/runs").json()
    # Development was not repeated: the resumed step is the review of the same developer run.
    assert runs[2]["role"] == "reviewer" and runs[2]["status"] == "succeeded"
    assert runs[2]["commit_sha"] == runs[0]["commit_sha"]


def test_paused_reviewing_task_resumes_its_held_review_job(client, project):
    t = _create(client, project)
    client.post(f"{API}/tasks/{t['id']}/start")
    assert drain(max_jobs=1) == 1  # development only; the review job is now queued
    assert _task(client, t["id"])["state"] == "reviewing"
    assert client.post(f"{API}/tasks/{t['id']}/pause").json()["state"] == "paused"
    assert drain() == 0  # the held review does not run while paused
    assert client.post(f"{API}/tasks/{t['id']}/resume").json()["state"] == "reviewing"
    drain()
    assert _task(client, t["id"])["state"] == "awaiting_approval"


def _plan(client, tid, status="pending"):
    items = client.get(f"{API}/approvals", params={"task_id": tid}).json()
    return [a for a in items if a["category"] == "plan" and a["status"] == status]


def test_plan_approval_gates_the_start(client, project):
    t = _create(client, project, metadata_json={"require_plan_approval": True})
    r = client.post(f"{API}/tasks/{t['id']}/start")
    assert r.json()["state"] == "ready" and r.json()["state_reason"] == "waiting for plan approval"
    assert drain() == 0  # nothing runs before the plan is approved
    client.post(f"{API}/tasks/{t['id']}/start")  # idempotent: still one pending plan
    plans = _plan(client, t["id"])
    assert len(plans) == 1
    snap = plans[0]["snapshot"]
    assert snap["estimated_cost"] is None and snap["acceptance_criteria"] == ["works", "tested"]
    assert snap["developer"]["provider"] != snap["reviewer"]["provider"]
    r = client.post(f"{API}/approvals/{plans[0]['id']}/approve", json={"target_hash": plans[0]["target_hash"]})
    assert r.status_code == 200, r.text
    assert _task(client, t["id"])["state"] == "queued"
    drain()
    assert _task(client, t["id"])["state"] == "awaiting_approval"


def test_plan_approval_is_superseded_by_an_edit_and_reject_returns_to_draft(client, project):
    t = _create(client, project, metadata_json={"require_plan_approval": True})
    client.post(f"{API}/tasks/{t['id']}/start")
    old = _plan(client, t["id"])[0]
    task = _task(client, t["id"])
    r = client.patch(f"{API}/tasks/{t['id']}", json={"expected_version": task["version"], "title": "changed"})
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/approvals/{old['id']}/approve", json={"target_hash": old["target_hash"]})
    assert r.status_code == 409  # the plan shown is no longer the task
    assert _task(client, t["id"])["state"] == "ready"
    client.post(f"{API}/tasks/{t['id']}/start")
    new = _plan(client, t["id"])
    assert len(new) == 1 and new[0]["id"] != old["id"] and new[0]["snapshot"]["title"] == "changed"
    r = client.post(f"{API}/approvals/{new[0]['id']}/reject", json={"reason": "split it first", "rework": False})
    assert r.status_code == 200
    task = _task(client, t["id"])
    assert task["state"] == "draft" and "split it first" in task["state_reason"]
    assert drain() == 0
