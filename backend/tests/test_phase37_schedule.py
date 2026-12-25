"""Version 37: start later (ADR-087) — tasks wait for a set time, then start by themselves."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.services import tasks as svc
from tests.conftest import drain

API = "/api/v1"


def _batch(client, project, titles, **extra):
    r = client.post(f"{API}/tasks/batch", json={"start": True, **extra, "tasks": [
        {"project_id": project["id"], "title": t, "metadata_json": {"mock_scenario": "pass"}} for t in titles]})
    assert r.status_code == 201, r.text
    return [t["id"] for t in r.json()]


def _jobs(task_id):
    """What the queue holds for a task: shown when a drained task did not reach the expected state."""
    from sqlalchemy import select

    from app.models import AgentRun, Job

    with session_scope() as db:
        jobs = [(j.kind, j.status, j.attempts, str(j.run_after), j.last_error[:300])
                for j in db.scalars(select(Job).where(Job.task_id == task_id).order_by(Job.id))]
        runs = [(r.role, r.agent_instance_id, r.status, (r.error or "")[:300])
                for r in db.scalars(select(AgentRun).order_by(AgentRun.id))]
    return {"jobs": jobs, "all_runs": runs}


def _run(at):
    with session_scope() as db:
        return svc.start_scheduled(db, at)


def test_batch_waits_for_its_time_then_starts(client, project):
    at = datetime.now(UTC) + timedelta(hours=2)
    a, b = _batch(client, project, ["a", "b"], start_at=at.isoformat())
    for t in (a, b):
        task = client.get(f"{API}/tasks/{t}").json()
        assert task["state"] == "ready" and task["metadata_json"]["start_at"]
    assert _run(at - timedelta(minutes=1)) == []
    assert _run(at + timedelta(seconds=1)) == [a, b]
    drain()
    assert client.get(f"{API}/tasks/{a}").json()["state"] == "awaiting_approval", _jobs(a)
    assert "start_at" not in client.get(f"{API}/tasks/{a}").json()["metadata_json"]
    assert "task.scheduled_started" in [e["event_type"] for e in client.get(f"{API}/tasks/{a}/events").json()]
    assert _run(at + timedelta(hours=1)) == []                         # once only


def test_a_time_in_the_past_starts_now(client, project):
    (a,) = _batch(client, project, ["now"], start_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat())
    assert client.get(f"{API}/tasks/{a}").json()["state"] == "queued"


def test_chain_only_first_carries_the_time(client, project):
    at = datetime.now(UTC) + timedelta(hours=1)
    a, b = _batch(client, project, ["first", "second"], start_at=at.isoformat(), chain=True)
    assert "start_at" not in client.get(f"{API}/tasks/{b}").json()["metadata_json"]
    assert _run(at + timedelta(seconds=1)) == [a]
    assert client.get(f"{API}/tasks/{b}").json()["state"] == "ready"


def test_nothing_starts_while_on_hold(client, project):
    at = datetime.now(UTC) + timedelta(minutes=10)
    (a,) = _batch(client, project, ["held"], start_at=at.isoformat())
    client.post(f"{API}/tasks/pause-all")
    assert _run(at + timedelta(seconds=1)) == []
    client.post(f"{API}/tasks/resume-all")
    assert _run(at + timedelta(seconds=1)) == [a]


def test_time_reached_but_dependency_open_becomes_auto_start(client, project):
    first = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "dep",
                                              "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    at = datetime.now(UTC) + timedelta(minutes=10)
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "later", "depends_on": [first],
                                          "metadata_json": {"mock_scenario": "pass", "start_at": at.isoformat()}})
    later = r.json()["id"]
    assert _run(at + timedelta(seconds=1)) == []
    meta = client.get(f"{API}/tasks/{later}").json()["metadata_json"]
    assert meta.get("auto_start") is True and "start_at" not in meta


def test_dashboard_counts_scheduled_tasks(client, project):
    assert client.get(f"{API}/dashboard").json()["scheduled"] == {"count": 0, "next_at": None}
    soon, late = datetime.now(UTC) + timedelta(hours=1), datetime.now(UTC) + timedelta(hours=5)
    _batch(client, project, ["late"], start_at=late.isoformat())
    _batch(client, project, ["soon"], start_at=soon.isoformat())
    s = client.get(f"{API}/dashboard").json()["scheduled"]
    assert s["count"] == 2 and datetime.fromisoformat(s["next_at"]) == soon.replace(microsecond=soon.microsecond)


def test_cancelling_the_schedule_keeps_the_task_ready(client, project):
    at = datetime.now(UTC) + timedelta(minutes=10)
    (a,) = _batch(client, project, ["x"], start_at=at.isoformat())
    task = client.get(f"{API}/tasks/{a}").json()
    meta = {k: v for k, v in task["metadata_json"].items() if k != "start_at"}
    r = client.patch(f"{API}/tasks/{a}", json={"expected_version": task["version"], "metadata_json": meta})
    assert r.status_code == 200, r.text
    assert _run(at + timedelta(seconds=1)) == [] and client.get(f"{API}/tasks/{a}").json()["state"] == "ready"


def test_digest_counts_scheduled_starts_and_lists_upcoming(client, project):
    at = datetime.now(UTC) + timedelta(minutes=10)
    a, b = _batch(client, project, ["now-ish", "tomorrow"], start_at=at.isoformat())
    with session_scope() as db:
        from app.models import Task
        db.get(Task, b).metadata_json = {**db.get(Task, b).metadata_json,
                                         "start_at": (at + timedelta(days=1)).isoformat()}
    _run(at + timedelta(seconds=1))
    d = client.get(f"{API}/reports/digest").json()
    assert d["scheduled_started"] == 1 and [x["task_id"] for x in d["upcoming"]] == [b]
    md = client.get(f"{API}/reports/digest.md").text
    assert "接下来定时开始" in md and "tomorrow" in md and "定时 1 次" in md


def test_starting_by_hand_uses_up_the_schedule(client, project):
    at = datetime.now(UTC) + timedelta(hours=3)
    (a,) = _batch(client, project, ["early"], start_at=at.isoformat())
    client.post(f"{API}/tasks/{a}/start")
    assert "start_at" not in client.get(f"{API}/tasks/{a}").json()["metadata_json"]
    assert client.get(f"{API}/dashboard").json()["scheduled"]["count"] == 0


def test_a_failed_scheduled_start_shows_in_attention(client, project, monkeypatch):
    from app.services.errors import Conflict

    at = datetime.now(UTC) + timedelta(minutes=10)
    (a,) = _batch(client, project, ["nobody free"], start_at=at.isoformat())

    def refuse(session, task_id):
        raise Conflict("no developer available", code="no_agent")

    monkeypatch.setattr(svc, "start_task", refuse)
    assert _run(at + timedelta(seconds=1)) == []
    items = [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "auto_start_failed"]
    assert [(i["task_id"], i["reason"]) for i in items] == [(a, "no developer available")]
    monkeypatch.undo()
    client.post(f"{API}/tasks/{a}/start")                    # a person starts it: the item goes away
    assert not [i for i in client.get(f"{API}/attention").json()["items"] if i["kind"] == "auto_start_failed"]


def test_a_draft_can_be_scheduled_from_its_page(client, project):
    """ADR-116: the task page sets start_at (and submits a draft) with one PATCH."""
    t = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "draft", "submit": False,
                                         "metadata_json": {"mock_scenario": "pass"}}).json()
    at = datetime.now(UTC) + timedelta(hours=1)
    meta = {**t["metadata_json"], "start_at": at.isoformat()}
    body = {"expected_version": t["version"], "state": "ready", "metadata_json": meta}
    r = client.patch(f"{API}/tasks/{t['id']}", json=body)
    assert r.status_code == 200, r.text
    assert _run(at + timedelta(seconds=1)) == [t["id"]]
