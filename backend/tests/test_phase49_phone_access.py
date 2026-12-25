"""Version 49: phone access wizard (ADR-145). The host script reports the Tailscale address here."""

from sqlalchemy import func, select

from app.api.system import token_strength
from app.db import session_scope
from app.models import AuditLog

API = "/api/v1"


def test_starts_off_and_reports_token_strength(client):
    r = client.get(f"{API}/phone-access")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["url"] is None and body["updated_at"] is None
    assert body["token"] == "ok"          # tests use a 17-character token
    assert body["multi_user"] is False


def test_token_strength_rule():
    assert token_strength("change-me") == "default"
    assert token_strength("change-me-to-a-long-random-string") == "default"
    assert token_strength("short") == "short"
    assert token_strength("x" * 16) == "ok"


def test_script_switches_on_and_off(client):
    r = client.put(f"{API}/phone-access", json={"url": "https://My-PC.tail1234.ts.net/"})
    assert r.status_code == 200, r.text
    assert r.json()["url"] == "https://my-pc.tail1234.ts.net"
    assert client.get(f"{API}/phone-access").json()["updated_at"]
    r = client.put(f"{API}/phone-access", json={"url": None})
    assert r.status_code == 200 and r.json()["url"] is None
    # Not one of the editable settings: the settings form never lists it.
    assert "phone_access" not in client.get(f"{API}/settings").json()["editable"]
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "phone_access.set")) == 2


def test_only_tailscale_addresses(client):
    for bad in ("http://pc.tail1.ts.net", "https://evil.example.com", "https://pc.ts.net.evil.com",
                "javascript:alert(1)", "https://pc.tail1.ts.net/path", 42):
        r = client.put(f"{API}/phone-access", json={"url": bad})
        assert r.status_code == 422, bad


def test_observer_cannot_change_it(client):
    r = client.put(f"{API}/phone-access", json={"url": None},
                   headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 403
    r = client.get(f"{API}/phone-access", headers={"Authorization": "Bearer observer-token-1234567"})
    assert r.status_code == 200
