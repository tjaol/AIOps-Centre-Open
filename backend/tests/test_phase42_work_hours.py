"""Version 42: an agent can be limited to working hours, e.g. nights only (ADR-108)."""

from datetime import UTC, datetime

from app.services.assignment import in_work_hours, parse_work_hours

API = "/api/v1"


def test_parse_and_wrap_past_midnight():
    from app.models import AgentInstance

    assert parse_work_hours("22:00-08:00") == (1320, 480) and parse_work_hours("") is None
    assert parse_work_hours("8-9") is None and parse_work_hours("09:00-09:00") is None
    a = AgentInstance(id="x", config_json={"work_hours": "22:00-08:00"})       # no session: UTC
    assert in_work_hours(a, datetime(2026, 12, 4, 23, 0, tzinfo=UTC))
    assert in_work_hours(a, datetime(2026, 12, 4, 7, 59, tzinfo=UTC))
    assert not in_work_hours(a, datetime(2026, 12, 4, 12, 0, tzinfo=UTC))
    assert in_work_hours(AgentInstance(id="y", config_json={}), datetime(2026, 12, 4, 12, 0, tzinfo=UTC))


def test_agent_outside_its_hours_gets_no_new_work(client, project):
    agents = client.get(f"{API}/agents").json()
    claude = [a for a in agents if a["provider_id"] == "claude_code" and a["enabled"]]
    bad = {"config_json": {"work_hours": "8-9"}}
    assert client.patch(f"{API}/agents/{claude[0]['id']}", json=bad).status_code == 400
    now = datetime.now(UTC)
    closed = f"{(now.hour + 2) % 24:02d}:00-{(now.hour + 3) % 24:02d}:00"       # a window that is not now
    client.patch(f"{API}/settings", json={"digest_timezone": "UTC"})
    for a in claude:
        r = client.patch(f"{API}/agents/{a['id']}", json={"config_json": {**a["config_json"], "work_hours": closed}})
        assert r.status_code == 200, r.text
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "x",
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    task = client.get(f"{API}/tasks/{tid}").json()
    # Only Codex and the other providers can work now; whoever develops, no Claude account was picked.
    assert task["developer_agent_id"] not in [a["id"] for a in claude]
    assert task["reviewer_agent_id"] not in [a["id"] for a in claude]


def test_preflight_lists_working_hours(client):
    a = [x for x in client.get(f"{API}/agents").json() if x["enabled"]][0]
    client.patch(f"{API}/agents/{a['id']}", json={"config_json": {**a["config_json"], "work_hours": "22:00-08:00"}})
    checks = {c["key"]: c for c in client.get(f"{API}/preflight").json()["checks"]}
    assert f"{a['id']} 22:00-08:00" in checks["work_hours"]["values"]["list"]
