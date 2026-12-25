"""Version 17: change your own password; observers can sign out (ADR-043)."""

from sqlalchemy import select

from app.db import session_scope
from app.models import AuditLog
from tests.test_phase13_users import API, _as, _login, _user, multi_user  # noqa: F401


def test_observer_can_log_out_and_change_password(client, multi_user):  # noqa: F811
    _user(client, "viewer", "observer")
    first = _login(client, "viewer").json()["token"]
    second = _login(client, "viewer").json()["token"]

    # Observers stay read-only elsewhere...
    assert client.post(f"{API}/projects", headers=_as(first), json={"name": "x"}).status_code == 403
    # ...but can change their own password; the wrong current password is refused.
    bad = client.post(f"{API}/auth/password", headers=_as(first),
                      json={"current_password": "nope", "new_password": "a brand new passphrase"})
    assert bad.status_code == 403
    short = client.post(f"{API}/auth/password", headers=_as(first),
                        json={"current_password": "correct horse battery", "new_password": "short"})
    assert short.status_code == 422
    ok = client.post(f"{API}/auth/password", headers=_as(first),
                     json={"current_password": "correct horse battery", "new_password": "a brand new passphrase"})
    assert ok.status_code == 204, ok.text
    # This session keeps working, the other one is signed out, the old password no longer logs in.
    assert client.get(f"{API}/auth/me", headers=_as(first)).status_code == 200
    assert client.get(f"{API}/auth/me", headers=_as(second)).status_code == 401
    assert _login(client, "viewer").status_code == 401
    assert _login(client, "viewer", "a brand new passphrase").status_code == 200
    with session_scope() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "user.password_change")).actor_id == "user:viewer"

    assert client.post(f"{API}/auth/logout", headers=_as(first)).status_code == 204
    assert client.get(f"{API}/auth/me", headers=_as(first)).status_code == 401


def test_admin_token_has_no_password_to_change(client):
    r = client.post(f"{API}/auth/password", json={"current_password": "x", "new_password": "a brand new passphrase"})
    assert r.status_code == 422
