"""Version 35: a step moves to the other account of the same provider when its agent is off or full (ADR-081)."""

from app.db import session_scope
from tests.conftest import drain

API = "/api/v1"


def _start(client, project, **assign):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t", **assign,
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _rebalanced(client, tid):
    events = client.get(f"{API}/tasks/{tid}/events").json()
    return [e["payload"] for e in events if e["event_type"] == "task.rebalanced"]


def test_disabled_developer_is_replaced_even_if_chosen_by_hand(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    tid = _start(client, project, developer_agent_id="claude-01", reviewer_agent_id="codex-01")
    client.patch(f"{API}/agents/claude-01", json={"enabled": False})
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval" and task["developer_agent_id"] == "claude-02"
    expected = {"role": "developer", "from": "claude-01", "to": "claude-02", "why": "unavailable"}
    assert _rebalanced(client, tid) == [expected]


def _occupy(agent_id, project_id):
    from app.models import AgentRun, Task
    with session_scope() as db:
        other = Task(project_id=project_id, title="elsewhere", state="running")
        db.add(other)
        db.flush()
        db.add(AgentRun(task_id=other.id, agent_instance_id=agent_id, provider_id="claude_code", role="developer"))


def test_full_account_hands_a_new_task_to_the_free_one(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/agents/codex-01", json={"capabilities": ["review"]})   # only Claude can develop
    tid = _start(client, project)
    dev = client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"]
    other = "claude-02" if dev == "claude-01" else "claude-01"
    client.patch(f"{API}/agents/{dev}", json={"max_concurrency": 1})
    _occupy(dev, project["id"])
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"] == other
    assert _rebalanced(client, tid)[0]["why"] == "busy"


def test_a_manual_choice_waits_for_its_agent_when_it_is_only_busy(client, project):
    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/agents/claude-01", json={"max_concurrency": 1})
    tid = _start(client, project, developer_agent_id="claude-01", reviewer_agent_id="codex-01")
    _occupy("claude-01", project["id"])
    drain(max_jobs=3)
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] == "claude-01" and task["state"] == "queued"
    assert _rebalanced(client, tid) == []


def test_automatic_choice_outside_working_hours_hands_over(client, project):
    """ADR-111: assigned automatically, then the account's working hours ended: the other account takes it."""
    from datetime import UTC, datetime

    client.patch(f"{API}/agents/claude-02", json={"enabled": True})
    client.patch(f"{API}/agents/codex-01", json={"config_json": {}})
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    dev = client.get(f"{API}/tasks/{tid}").json()["developer_agent_id"]
    assert dev.startswith("claude"), dev
    other = "claude-02" if dev == "claude-01" else "claude-01"
    client.patch(f"{API}/agents/{other}", json={"enabled": True})
    h = datetime.now(UTC).hour
    client.patch(f"{API}/settings", json={"digest_timezone": "UTC"})
    closed = f"{(h + 2) % 24:02d}:00-{(h + 3) % 24:02d}:00"
    client.patch(f"{API}/agents/{dev}", json={"config_json": {"work_hours": closed}})
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["developer_agent_id"] == other
    assert _rebalanced(client, tid)[0]["why"] == "unavailable"
