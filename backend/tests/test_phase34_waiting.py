"""Version 34: tasks wait for usage to come back, then carry on by themselves (ADR-077)."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.services import waiting
from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": scenario,
                                           "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _resume(at):
    with session_scope() as db:
        return waiting.resume_waiting(db, at)


def test_recognises_limit_messages():
    for msg in ("Claude AI usage limit reached|1764835200", "agent_error: 429 Too Many Requests",
                "You've hit your usage limit. Upgrade to Pro", "rate_limit_error: slow down"):
        assert waiting.is_provider_limit(msg), msg
    for msg in ("simulated agent crash", "", None, "tests failed: 3 errors"):
        assert not waiting.is_provider_limit(msg), msg


def test_provider_limit_waits_then_resumes(client, project):
    tid = _task(client, project, "provider_limit_once")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["state_reason"].startswith("provider_limit")
    wait = task["metadata_json"]["limit_wait"]
    assert wait["tries"] == 1 and wait["minutes"] == 30
    until = datetime.fromisoformat(wait["until"])
    assert _resume(until - timedelta(minutes=1)) == []          # not yet
    assert _resume(until + timedelta(seconds=1)) == [tid]
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    types = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert "task.provider_limit" in types and "task.auto_resumed" in types and "task.auto_retried" not in types


def test_wait_doubles_and_gives_up(monkeypatch):
    from app.config import get_settings
    from app.models import Task

    monkeypatch.setattr(get_settings(), "provider_limit_max_tries", 3)
    now = datetime(2026, 12, 4, tzinfo=UTC)
    t = Task(title="x", metadata_json={})
    minutes = []
    for _ in range(3):
        p = waiting.plan_wait(t, now)
        assert p is not None
        minutes.append(p["minutes"])
        t.metadata_json = {"limit_wait": p}
    assert minutes == [30, 60, 120]
    assert waiting.plan_wait(t, now) is None


def test_own_cap_resumes_once_the_window_frees(client, project):
    from app.models import AgentInstance, Task

    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "capped"}).json()["id"]
    with session_scope() as db:               # as the pipeline leaves it after hitting claude-01's own cap
        task = db.get(Task, tid)
        task.state = "blocked"
        task.state_reason = "usage_limit: claude-01 used 100 tokens in the last 24h (its own limit 50)"
        task.metadata_json = {"last_failure_kind": "usage_limit", "mock_scenario": "pass"}
        agent = db.get(AgentInstance, "claude-01")
        agent.config_json = {"daily_token_limit": 50}
        from app.services.events import append_event
        append_event(db, task, "task.usage_limit", {"agent_id": "claude-01", "role": "developer"})
    # No usage recorded in the window any more, so the cap is clear and the task carries on.
    assert _resume(datetime.now(UTC)) == [tid]
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "queued"


def test_task_budget_never_resumes_by_itself(client, project):
    from app.models import Task

    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "over budget"}).json()["id"]
    with session_scope() as db:
        task = db.get(Task, tid)
        task.state = "blocked"
        task.state_reason = f"usage_limit: task #{tid} used 10 tokens over its runs (budget 5)"
    assert _resume(datetime.now(UTC)) == []


def _dev_task(client, project, dev="claude-01", rev="codex-01"):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "limited",
                                           "developer_agent_id": dev, "reviewer_agent_id": rev,
                                           "metadata_json": {"mock_scenario": "provider_limit_once"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def test_claude_a_limited_hands_over_to_claude_b(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _dev_task(client, project)
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert task["developer_agent_id"] == "claude-02" and task["reviewer_agent_id"] == "codex-01"
    ev = [e for e in client.get(f"{API}/tasks/{tid}/events").json() if e["event_type"] == "task.failover"]
    assert ev and ev[0]["payload"] == {"role": "developer", "from": "claude-01", "to": "claude-02"}


def test_no_handover_when_the_other_account_is_off_or_limited_too(client, project):
    tid = _dev_task(client, project)            # claude-02 is disabled by default
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "blocked"

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    with session_scope() as db:                 # B reported its own limit an hour ago
        from app.models import Task
        from app.services.events import append_event
        append_event(db, db.get(Task, tid), "task.provider_limit", {"agent_id": "claude-02"})
    tid2 = _dev_task(client, project)
    drain()
    t2 = client.get(f"{API}/tasks/{tid2}").json()
    assert t2["state"] == "blocked" and t2["developer_agent_id"] == "claude-01"


def test_new_work_avoids_an_account_that_just_hit_its_limit(client, project):
    from app.models import Task
    from app.services.events import append_event

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    first = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x"}).json()["id"]
    with session_scope() as db:
        append_event(db, db.get(Task, first), "task.provider_limit", {"agent_id": "codex-01"})
        append_event(db, db.get(Task, first), "task.provider_limit", {"agent_id": "claude-01"})
    devs = []
    for i in range(2):
        tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": f"n{i}",
                                               "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
        client.post(f"{API}/tasks/{tid}/start")
        devs.append(client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"])
    assert devs[0] == "claude-02"          # the only account without a recent limit goes first


def test_overview_shows_who_waits_for_a_limit(client, project):
    tid = _dev_task(client, project)            # claude-02 off: claude-01 waits
    drain()
    agents = {a["id"]: a for a in client.get(f"{API}/dashboard").json()["agents"]}
    assert agents["claude-01"]["limited_until"] and agents["codex-01"]["limited_until"] is None
    items = client.get(f"{API}/attention").json()["items"]
    waiting_items = [i for i in items if i["kind"] == "waiting_for_limit"]
    assert len(waiting_items) == 1 and waiting_items[0]["count"] == 1 and waiting_items[0]["task_ids"] == [tid]
    assert not [i for i in items if i["kind"] == "task_blocked" and i["task_id"] == tid]


def test_overview_counts_tasks_in_hand(client, project):
    for i in range(2):
        tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": f"h{i}",
                                               "developer_agent_id": "codex-01", "reviewer_agent_id": "claude-01",
                                               "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
        client.post(f"{API}/tasks/{tid}/start")
    agents = {a["id"]: a for a in client.get(f"{API}/dashboard").json()["agents"]}
    assert agents["codex-01"]["backlog"] == 2 and agents["claude-01"]["backlog"] == 2


def test_failed_resume_is_not_repeated_every_minute(client, project, monkeypatch):
    from app.services import tasks
    from app.services.errors import Conflict

    def refuse(db, task_id):
        raise Conflict("independent reviewer unavailable", code="reviewer_unavailable")

    tid = _task(client, project, "provider_limit_once")
    drain()
    until = datetime.fromisoformat(client.get(f"{API}/tasks/{tid}").json()["metadata_json"]["limit_wait"]["until"])
    monkeypatch.setattr(tasks, "retry_task", refuse)
    at = until + timedelta(seconds=1)
    assert _resume(at) == [] and _resume(at + timedelta(minutes=1)) == []
    types = [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    assert types.count("task.auto_resume_failed") == 1
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "blocked"


def test_blocked_for_no_agent_starts_once_one_is_back(client, project):
    """ADR-107: a task that found no free agent at start carries on by itself when one is enabled again."""
    from app.models import AgentInstance

    with session_scope() as db:
        for a in db.query(AgentInstance).all():
            a.enabled = False
    tid = _task(client, project, "pass")
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "blocked" and task["state_reason"] in waiting.NO_AGENT
    now = datetime.now(UTC)
    assert _resume(now) == []                                    # still nobody: quiet, remembered
    assert "task.auto_resume_failed" not in [e["event_type"] for e in client.get(f"{API}/tasks/{tid}/events").json()]
    with session_scope() as db:
        for a in db.query(AgentInstance).filter(AgentInstance.adapter == "mock").all():
            a.enabled = True
    assert _resume(now + timedelta(minutes=1)) == []             # waits a few minutes between tries
    assert _resume(now + timedelta(minutes=6)) == [tid]
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
