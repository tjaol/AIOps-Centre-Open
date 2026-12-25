"""Version 38: retry every failed task at once (ADR-088)."""

from tests.conftest import drain

API = "/api/v1"


def _failed(client, project, title):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                           "metadata_json": {"mock_scenario": "dev_crash_once"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def test_retry_failed_retries_each_and_reports(client, project):
    a, b = _failed(client, project, "a"), _failed(client, project, "b")
    ok = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "fine",
                                          "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{ok}/start")
    drain()
    assert {client.get(f"{API}/tasks/{t}").json()["state"] for t in (a, b)} == {"failed"}
    r = client.post(f"{API}/tasks/retry-failed")
    assert r.status_code == 200 and r.json() == {"retried": [a, b], "skipped": []}
    drain()
    assert {client.get(f"{API}/tasks/{t}").json()["state"] for t in (a, b)} == {"awaiting_approval"}
    assert client.post(f"{API}/tasks/retry-failed").json() == {"retried": [], "skipped": []}


def test_retry_failed_filters_by_project(client, project):
    a = _failed(client, project, "a")
    drain()
    assert client.post(f"{API}/tasks/retry-failed", params={"project_id": project["id"] + 999}).json()["retried"] == []
    assert client.post(f"{API}/tasks/retry-failed", params={"project_id": project["id"]}).json()["retried"] == [a]
