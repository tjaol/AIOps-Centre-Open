"""Version 33: what happened while you were away (ADR-073)."""

from tests.conftest import drain

API = "/api/v1"


def _task(client, project, title, scenario):
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": title,
                                           "metadata_json": {"mock_scenario": scenario}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    return tid


def test_digest_lists_merged_stuck_and_agents(client, project):
    done = _task(client, project, "merged one", "pass")
    broken = _task(client, project, "broken one", "dev_crash")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": done}).json()[0]
    client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    drain()
    waiting = _task(client, project, "waiting one", "pass")
    drain()

    d = client.get(f"{API}/reports/digest").json()
    assert [x["task_id"] for x in d["delivered"]] == [done]
    assert d["delivered"][0]["merge_commit_sha"]
    assert [(x["task_id"], x["state"]) for x in d["stuck"]] == [(broken, "failed")]
    assert d["created"] == 3 and d["pending_approvals"] == 1
    assert d["review_verdicts"].get("pass", 0) >= 2
    runs = {a["agent_id"]: a for a in d["agents"]}
    assert sum(a["runs"] for a in runs.values()) >= 5
    assert sum(a["failed"] for a in runs.values()) == 1
    assert waiting not in [x["task_id"] for x in d["stuck"]]

    # A retried task that works now is no longer listed as stuck.
    client.post(f"{API}/tasks/{broken}/retry")
    assert client.get(f"{API}/reports/digest").json()["stuck"] == []

    md = client.get(f"{API}/reports/digest.md")
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    assert "过去 24 小时" in md.text and "merged one" in md.text and "/tasks/" in md.text


def test_window_is_validated_and_empty_is_fine(client):
    assert client.get(f"{API}/reports/digest", params={"hours": 0}).status_code == 422
    d = client.get(f"{API}/reports/digest", params={"hours": 1}).json()
    assert d["delivered"] == [] and d["agents"] == [] and d["created"] == 0
    assert "合并 / 交付：0" in client.get(f"{API}/reports/digest.md", params={"hours": 1}).text


def test_daily_push_once_after_the_time(monkeypatch, client):
    from datetime import UTC, datetime

    from app.config import get_settings
    from app.db import session_scope
    from app.services import digest, notify

    sent = []
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)
    s = get_settings()
    monkeypatch.setattr(s, "notify_webhook_url", "https://example.invalid/hook")
    monkeypatch.setattr(s, "digest_timezone", "Asia/Shanghai")
    monkeypatch.setattr(s, "digest_push_at", "08:00")
    early = datetime(2026, 12, 3, 23, 30, tzinfo=UTC)    # 07:30 in Shanghai: too early
    late = datetime(2026, 12, 4, 0, 5, tzinfo=UTC)       # 08:05 in Shanghai
    with session_scope() as db:
        assert digest.push_if_due(db, early) is False
    with session_scope() as db:
        assert digest.push_if_due(db, late) is True
    with session_scope() as db:
        assert digest.push_if_due(db, late) is False     # once a day
    assert len(sent) == 1 and "过去 24 小时" in sent[0]["title"] and "合并 0" in sent[0]["body"]
    # The internal row is not an editable setting and does not show up on the Settings page.
    assert "digest_last_sent" not in client.get(f"{API}/settings").json()["editable"]


def test_daily_push_is_off_without_a_time_or_webhook(monkeypatch):
    from app.config import get_settings
    from app.db import session_scope
    from app.services import digest

    s = get_settings()
    monkeypatch.setattr(s, "notify_webhook_url", "https://example.invalid/hook")
    monkeypatch.setattr(s, "digest_push_at", "")
    with session_scope() as db:
        assert digest.push_if_due(db) is False
    monkeypatch.setattr(s, "digest_push_at", "25:00")
    with session_scope() as db:
        assert digest.push_if_due(db) is False


def test_push_time_and_zone_can_be_set_on_the_settings_page(monkeypatch, client):
    """ADR-100: no .env edit or restart needed; the saved value wins over DIGEST_PUSH_AT."""
    from datetime import UTC, datetime

    from app.config import get_settings
    from app.db import session_scope
    from app.services import digest, notify

    sent = []
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)
    monkeypatch.setattr(get_settings(), "notify_webhook_url", "https://example.invalid/hook")
    for bad in ({"digest_push_at": "25:00"}, {"digest_push_at": "8am"}, {"digest_timezone": "Shanghai"},
                {"digest_timezone": ""}):
        assert client.patch(f"{API}/settings", json=bad).status_code == 422, bad
    r = client.patch(f"{API}/settings", json={"digest_push_at": "07:30", "digest_timezone": "Asia/Shanghai"})
    assert r.status_code == 200 and r.json()["editable"]["digest_push_at"]["value"] == "07:30"
    with session_scope() as db:
        assert digest.push_if_due(db, datetime(2026, 12, 3, 23, 35, tzinfo=UTC)) is True   # 07:35 Shanghai
    assert len(sent) == 1
    assert client.patch(f"{API}/settings", json={"digest_push_at": ""}).status_code == 200   # off


def test_a_week_reads_as_days(client):
    """ADR-101: the overview offers 7 days; the Markdown says "7 天", not "168 小时"."""
    assert "过去 7 天" in client.get(f"{API}/reports/digest.md", params={"hours": 168}).text
    assert "过去 12 小时" in client.get(f"{API}/reports/digest.md", params={"hours": 12}).text


def test_monday_push_covers_the_week_when_turned_on(monkeypatch, client):
    from datetime import UTC, datetime

    from app.config import get_settings
    from app.db import session_scope
    from app.services import digest, notify

    sent = []
    monkeypatch.setattr(notify, "send", lambda msg: sent.append(msg) or True)
    monkeypatch.setattr(get_settings(), "notify_webhook_url", "https://example.invalid/hook")
    client.patch(f"{API}/settings", json={"digest_push_at": "08:00", "digest_timezone": "UTC",
                                          "digest_weekly_monday": True})
    with session_scope() as db:
        assert digest.push_if_due(db, datetime(2026, 12, 7, 8, 1, tzinfo=UTC))     # a Monday
    with session_scope() as db:
        assert digest.push_if_due(db, datetime(2026, 12, 8, 8, 1, tzinfo=UTC))     # Tuesday
    assert "过去 7 天" in sent[0]["title"] and "过去 24 小时" in sent[1]["title"]
