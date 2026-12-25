"""Version 40: check before leaving it running overnight (ADR-099)."""

from datetime import UTC, datetime, timedelta

API = "/api/v1"


def _checks(client):
    r = client.get(f"{API}/preflight")
    assert r.status_code == 200, r.text
    return r.json()["level"], {c["key"]: c for c in r.json()["checks"]}


def test_preflight_reports_work_hold_and_mock_agents(client, project):
    level, c = _checks(client)
    assert c["agents"]["level"] == "ok" and c["mock_agents"]["level"] == "warn"   # the test agents are Mock
    assert c["work"]["level"] == "warn" and c["hold"]["level"] == "ok"
    at = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    client.post(f"{API}/tasks/batch", json={"start": True, "start_at": at, "tasks": [
        {"project_id": project["id"], "title": "tonight", "metadata_json": {"mock_scenario": "pass"}}]})
    _, c = _checks(client)
    assert c["work"]["level"] == "ok" and c["work"]["values"]["scheduled"] == 1
    client.post(f"{API}/tasks/pause-all")
    level, c = _checks(client)
    assert level == "bad" and c["hold"]["level"] == "bad"


def test_no_cross_provider_pair_is_bad(client):
    from app.db import session_scope
    from app.models import AgentInstance

    with session_scope() as db:
        for a in db.query(AgentInstance).all():
            a.enabled = a.provider_id == "claude_code"
    level, c = _checks(client)
    assert level == "bad" and c["agents"]["level"] == "bad"
