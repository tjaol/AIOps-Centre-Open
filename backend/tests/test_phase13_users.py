"""Version 13: optional named accounts (ADR-039). Off by default; the admin token keeps working."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.auth.users import hash_password, verify_password
from app.config import get_settings
from app.db import session_scope
from app.models import Approval, AuditLog, UserSession

API = "/api/v1"


@pytest.fixture
def multi_user(monkeypatch):
    monkeypatch.setattr(get_settings(), "multi_user_enabled", True)


def _user(client, username, role, password="correct horse battery"):
    r = client.post(f"{API}/users", json={"username": username, "role": role, "password": password})
    assert r.status_code == 201, r.text
    return r.json()


def _login(client, username, password="correct horse battery"):
    return client.post(f"{API}/auth/login", json={"username": username, "password": password},
                       headers={"Authorization": ""})


def _as(token):
    return {"Authorization": f"Bearer {token}"}


def test_off_by_default_admin_token_unchanged(client):
    assert client.get(f"{API}/auth/config").json() == {"multi_user": False}
    me = client.get(f"{API}/auth/me").json()
    assert me["role"] == "admin" and me["actor"] == "admin" and me["user"] is None
    # Users can be prepared while the switch is off, but nobody can log in with them.
    _user(client, "alice", "operator")
    assert _login(client, "alice").status_code == 404


def test_login_roles_and_admin_only_routes(client, multi_user, project):
    _user(client, "op", "operator")
    _user(client, "viewer", "observer")
    assert _login(client, "op", "wrong password!!").status_code == 401
    assert _login(client, "nobody").status_code == 401
    r = _login(client, "op")
    assert r.status_code == 200, r.text
    op = r.json()["token"]
    assert op.startswith("aos_")
    viewer = _login(client, "viewer").json()["token"]

    me = client.get(f"{API}/auth/me", headers=_as(op)).json()
    assert me["role"] == "operator" and me["actor"] == "user:op" and me["user"]["username"] == "op"
    # Operators run tasks...
    tid = client.post(f"{API}/tasks", headers=_as(op), json={
        "project_id": project["id"], "title": "t", "acceptance_criteria": ["x"]}).json()["id"]
    assert client.post(f"{API}/tasks/{tid}/start", headers=_as(op)).status_code == 200
    # ...but cannot change agents, settings, projects or users.
    assert client.patch(f"{API}/agents/claude-01", headers=_as(op), json={"enabled": False}).status_code == 403
    assert client.patch(f"{API}/settings", headers=_as(op), json={"log_retention_days": 1}).status_code == 403
    assert client.post(f"{API}/projects", headers=_as(op), json={"name": "x"}).status_code == 403
    assert client.get(f"{API}/users", headers=_as(op)).status_code == 403
    # Observers only read.
    assert client.get(f"{API}/tasks/{tid}", headers=_as(viewer)).status_code == 200
    assert client.post(f"{API}/tasks/{tid}/pause", headers=_as(viewer)).status_code == 403
    # The admin token still works as a break-glass login.
    assert client.get(f"{API}/users").status_code == 200
    with session_scope() as s:
        actors = {a.actor_id for a in s.scalars(select(AuditLog))}
    assert "user:op" in actors


def test_approvals_record_who_decided(client, multi_user, project):
    from tests.conftest import drain

    _user(client, "op", "operator")
    op = _login(client, "op").json()["token"]
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                            "acceptance_criteria": ["x"],
                                            "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    (appr,) = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()
    r = client.post(f"{API}/approvals/{appr['id']}/approve", headers=_as(op), json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    with session_scope() as s:
        assert s.get(Approval, appr["id"]).decided_by == "user:op"


def test_logout_disable_and_expiry(client, multi_user):
    user = _user(client, "op", "operator")
    token = _login(client, "op").json()["token"]
    assert client.post(f"{API}/auth/logout", headers=_as(token)).status_code == 204
    assert client.get(f"{API}/auth/me", headers=_as(token)).status_code == 401
    token = _login(client, "op").json()["token"]
    assert client.patch(f"{API}/users/{user['id']}", json={"enabled": False}).status_code == 200
    assert client.get(f"{API}/auth/me", headers=_as(token)).status_code == 401
    assert _login(client, "op").status_code == 401
    client.patch(f"{API}/users/{user['id']}", json={"enabled": True})
    token = _login(client, "op").json()["token"]
    with session_scope() as s:
        for sess in s.scalars(select(UserSession)):
            sess.expires_at = sess.created_at - timedelta(hours=1)
    assert client.get(f"{API}/auth/me", headers=_as(token)).status_code == 401
    # Session tokens are stored only as hashes.
    with session_scope() as s:
        assert all(token not in sess.token_hash for sess in s.scalars(select(UserSession)))


def test_session_tokens_ignored_when_switch_is_off(client, multi_user, monkeypatch):
    _user(client, "op", "operator")
    token = _login(client, "op").json()["token"]
    monkeypatch.setattr(get_settings(), "multi_user_enabled", False)
    assert client.get(f"{API}/auth/me", headers=_as(token)).status_code == 401


def test_validation_and_hashing(client):
    assert client.post(f"{API}/users", json={"username": "a", "password": "x" * 12}).status_code == 422
    assert client.post(f"{API}/users", json={"username": "bob", "password": "short"}).status_code == 422
    _user(client, "bob", "observer")
    assert client.post(f"{API}/users", json={"username": "bob", "password": "x" * 12}).status_code == 409
    stored = hash_password("correct horse battery")
    assert stored.startswith("scrypt$") and verify_password("correct horse battery", stored)
    assert not verify_password("wrong", stored) and not verify_password("x", "garbage")
