"""Version 32: a failed agent run is retried by itself (ADR-072)."""

from tests.conftest import drain

API = "/api/v1"


def _task(client, project, scenario):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": scenario,
                                           "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def _events(client, tid):
    return [e for e in client.get(f"{API}/tasks/{tid}/events").json() if e["event_type"].startswith("task.auto_retr")]


def test_one_crash_is_retried_and_the_task_carries_on(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    tid = _task(client, project, "dev_crash_once")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "awaiting_approval", task["state_reason"]
    assert task["metadata_json"]["auto_retries"] == 1
    ev = _events(client, tid)
    assert [e["event_type"] for e in ev] == ["task.auto_retried"]
    assert ev[0]["payload"]["attempt"] == 1 and "first run only" in ev[0]["payload"]["error"]
    dev_runs = [r for r in client.get(f"{API}/tasks/{tid}/runs").json() if r["role"] == "developer"]
    assert [r["status"] for r in dev_runs][:2] == ["failed", "succeeded"]


def test_retries_stop_at_the_limit(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 2})
    tid = _task(client, project, "dev_crash")
    drain()
    task = client.get(f"{API}/tasks/{tid}").json()
    assert task["state"] == "failed"
    assert len([r for r in client.get(f"{API}/tasks/{tid}/runs").json() if r["role"] == "developer"]) == 3
    assert task["metadata_json"]["auto_retries"] == 2
    # A person retrying gets a fresh allowance.
    assert client.post(f"{API}/tasks/{tid}/retry").status_code == 200
    assert "auto_retries" not in client.get(f"{API}/tasks/{tid}").json()["metadata_json"]


def test_off_by_setting(client, project):
    client.patch(f"{API}/settings", json={"task_auto_retries": 0})
    tid = _task(client, project, "dev_crash_once")
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "failed"
    assert _events(client, tid) == []


def test_setting_is_validated(client):
    assert client.patch(f"{API}/settings", json={"task_auto_retries": 6}).status_code == 422
    assert client.get(f"{API}/settings").json()["editable"]["task_auto_retries"]["value"] == 0


def _pushes_and_retros(monkeypatch):
    """Record "任务失败" pushes and retrospectives (ADR-159)."""
    from app.services import learning, notify

    seen = {"pushes": [], "retros": []}
    monkeypatch.setattr(notify, "enabled", lambda session=None: True)
    monkeypatch.setattr(notify, "in_quiet_hours", lambda session, now=None: False)
    monkeypatch.setattr(notify, "send", lambda msg: seen["pushes"].append(msg["title"]) or True)
    real = learning.retrospect
    monkeypatch.setattr(learning, "retrospect",
                        lambda s, task, outcome: seen["retros"].append(outcome) or real(s, task, outcome))
    return seen


def test_a_failure_that_is_retried_is_not_announced_or_scored(client, project, monkeypatch):
    import time

    seen = _pushes_and_retros(monkeypatch)
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    tid = _task(client, project, "dev_crash_once")
    drain()
    time.sleep(0.3)   # pushes go out on a thread after commit
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "awaiting_approval"
    assert "任务失败" not in seen["pushes"] and "failed" not in seen["retros"]
    changed = [e["payload"] for e in client.get(f"{API}/tasks/{tid}/events").json()
               if e["event_type"] == "task.state_changed" and e["payload"]["to"] == "failed"]
    assert changed and changed[0]["auto_retry"] is True
    assert "retry_pending" not in client.get(f"{API}/tasks/{tid}").json()["metadata_json"]


def test_the_final_failure_is_still_announced_and_scored(client, project, monkeypatch):
    import time

    seen = _pushes_and_retros(monkeypatch)
    client.patch(f"{API}/settings", json={"task_auto_retries": 1})
    tid = _task(client, project, "dev_crash")
    drain()
    time.sleep(0.3)
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "failed"
    assert seen["pushes"].count("任务失败") == 1 and seen["retros"].count("failed") == 1
