"""Webhook notifications: sent after commit only, carry what the human needs, never the URL."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.config import get_settings
from app.db import session_scope
from app.services import notify
from tests.conftest import drain

API = "/api/v1"


@pytest.fixture
def receiver(monkeypatch):
    got: list[dict] = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):  # silence
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(get_settings(), "notify_webhook_url", f"http://127.0.0.1:{srv.server_port}/push/SECRETKEY")
    yield got
    srv.shutdown()


def _wait(got, n, timeout=10):
    deadline = time.monotonic() + timeout
    while len(got) < n and time.monotonic() < deadline:
        time.sleep(0.05)
    return got


def test_human_is_notified_for_plan_and_final_approval(client, project, receiver):
    meta = {"require_plan_approval": True, "mock_scenario": "pass"}
    t = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "Notify me",
                                          "acceptance_criteria": ["x"], "metadata_json": meta}).json()
    client.post(f"{API}/tasks/{t['id']}/start")
    _wait(receiver, 1)
    assert receiver[0]["title"].startswith("计划审批") and f"#{t['id']} Notify me" in receiver[0]["body"]
    plan = [a for a in client.get(f"{API}/approvals", params={"task_id": t["id"]}).json() if a["category"] == "plan"][0]
    # ADR-225: a tap on the push opens this very card
    assert receiver[0]["url"].endswith(f"/approvals?focus={plan['id']}")
    assert receiver[0]["text"] and receiver[0]["content"]
    client.post(f"{API}/approvals/{plan['id']}/approve", json={"target_hash": plan["target_hash"]})
    drain()
    _wait(receiver, 2)
    assert any(m["title"].startswith("最终审批") for m in receiver)
    assert all("SECRETKEY" not in json.dumps(m) for m in receiver)


def test_rolled_back_changes_never_notify(project, receiver):
    try:
        with session_scope() as s:
            notify.collect(s, 1, "x", "approval.requested", {"category": "final"})
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    time.sleep(0.5)
    assert receiver == []


def test_quiet_events_and_disabled_webhook(monkeypatch):
    assert notify.build(1, "t", "run.message", {}) is None
    assert notify.build(1, "t", "task.state_changed", {"to": "running"}) is None
    assert notify.build(1, "t", "task.state_changed", {"to": "failed", "reason": "boom"})["title"] == "任务失败"
    monkeypatch.setattr(get_settings(), "notify_webhook_url", "")
    assert notify.send({"title": "x"}) is False


def test_blocks_the_platform_clears_by_itself_are_not_pushed():
    from app.services.notify import build

    for reason in ("provider_limit: claude-01 reported a limit; retrying around 23:00",
                   "usage_limit: claude_code used 1000 tokens in the last 24h"):
        assert build(1, "t", "task.state_changed", {"to": "blocked", "reason": reason}) is None, reason
    for reason in ("usage_limit: task #1 used 900 tokens (its own limit 500)", "escalated to human: x"):
        assert build(1, "t", "task.state_changed", {"to": "blocked", "reason": reason}) is not None, reason


def test_quiet_hours_hold_task_pushes(client):
    """ADR-117."""
    from datetime import UTC, datetime

    assert client.patch(f"{API}/settings", json={"push_quiet_hours": "7pm-8"}).status_code == 422
    client.patch(f"{API}/settings", json={"push_quiet_hours": "23:00-07:30", "digest_timezone": "UTC"})
    with session_scope() as db:
        assert notify.in_quiet_hours(db, datetime(2026, 12, 4, 23, 30, tzinfo=UTC))
        assert notify.in_quiet_hours(db, datetime(2026, 12, 5, 7, 0, tzinfo=UTC))
        assert not notify.in_quiet_hours(db, datetime(2026, 12, 5, 8, 0, tzinfo=UTC))
    client.patch(f"{API}/settings", json={"push_quiet_hours": ""})
    with session_scope() as db:
        assert not notify.in_quiet_hours(db, datetime(2026, 12, 4, 23, 30, tzinfo=UTC))
