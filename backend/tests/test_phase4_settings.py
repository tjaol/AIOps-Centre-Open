"""Night segment 4: editable settings (ADR-025), log retention (ADR-025), observer role (ADR-026),
agent network allowlist (ADR-027)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update

from app.adapters.policy import decide, domain_allowed
from app.db import session_scope
from app.models import AppSetting, AuditLog, RunArtifact, Task, TaskEvent
from app.services import retention, runtime_settings
from tests.conftest import drain

API = "/api/v1"
OBSERVER = {"Authorization": "Bearer observer-token-1234567"}


def _finished_task(client, project) -> int:
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "done one",
                                         "acceptance_criteria": ["ok"], "metadata_json": {"mock_scenario": "pass"}})
    tid = r.json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    appr = client.get(f"{API}/approvals", params={"status": "pending", "task_id": tid}).json()[0]
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    drain()
    assert client.get(f"{API}/tasks/{tid}").json()["state"] == "completed"
    return tid


def _counts(tid: int) -> tuple[int, int, int]:
    with session_scope() as s:
        verbose = s.scalar(select(func.count()).select_from(TaskEvent).where(
            TaskEvent.task_id == tid, TaskEvent.event_type.in_(retention.VERBOSE_EVENTS)))
        kept = s.scalar(select(func.count()).select_from(TaskEvent).where(
            TaskEvent.task_id == tid, TaskEvent.event_type.not_in(retention.VERBOSE_EVENTS)))
        arts = s.scalar(select(func.count()).select_from(RunArtifact).where(RunArtifact.kind == "test_report"))
    return verbose or 0, kept or 0, arts or 0


# ---------------------------------------------------------------- editable settings
def test_settings_defaults_come_from_env_and_saved_values_win(client):
    body = client.get(f"{API}/settings").json()
    ed = body["editable"]
    assert ed["log_retention_days"] == {"value": 30, "default": 30, "source": "env",
                                        "updated_at": None, "updated_by": None}
    assert "api.anthropic.com" in ed["agent_network_allowlist"]["value"]
    assert body["observer_enabled"] is True
    assert "observer-token" not in client.get(f"{API}/settings").text

    r = client.patch(f"{API}/settings", json={"log_retention_days": 90,
                                              "agent_network_allowlist": ["GitHub.com", " pypi.org ", "github.com"]})
    assert r.status_code == 200, r.text
    ed = r.json()["editable"]
    assert ed["log_retention_days"]["value"] == 90 and ed["log_retention_days"]["source"] == "saved"
    assert ed["agent_network_allowlist"]["value"] == ["github.com", "pypi.org"]
    with session_scope() as s:
        assert runtime_settings.get(s, "log_retention_days") == 90
        actions = s.scalars(select(AuditLog.target_id).where(AuditLog.action == "setting.update")).all()
        assert sorted(actions) == ["agent_network_allowlist", "log_retention_days"]

    # null resets to the .env default
    r = client.patch(f"{API}/settings", json={"log_retention_days": None})
    assert r.json()["editable"]["log_retention_days"]["source"] == "env"
    with session_scope() as s:
        assert s.get(AppSetting, "log_retention_days") is None


def test_settings_reject_bad_values_and_unknown_keys_without_saving_anything(client):
    for bad in ({"log_retention_days": 3}, {"log_retention_days": "30"}, {"log_retention_days": True},
                {"agent_network_allowlist": ["https://github.com"]}, {"agent_network_allowlist": ["*"]},
                {"agent_network_allowlist": ["github.com/x"]}, {"admin_token": "x"},
                {"log_retention_days": 60, "test_sandbox": "off"}):
        r = client.patch(f"{API}/settings", json=bad)
        assert r.status_code == 422, (bad, r.text)
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(AppSetting)) == 0
    assert client.patch(f"{API}/settings", json={"log_retention_days": 0}).status_code == 200


# ---------------------------------------------------------------- retention
def test_retention_removes_chatter_of_old_finished_tasks_and_keeps_the_audit_trail(client, project):
    tid = _finished_task(client, project)
    verbose, kept, arts = _counts(tid)
    assert verbose > 0 and kept > 0 and arts > 0

    # Finished today: nothing to do yet.
    with session_scope() as s:
        assert retention.purge(s)["events"] == 0
    # Pretend it finished 31 days ago.
    with session_scope() as s:
        s.execute(update(Task).where(Task.id == tid).values(updated_at=datetime.now(UTC) - timedelta(days=31)))
    dry = client.post(f"{API}/maintenance/log-cleanup").json()
    assert dry == {"days": 30, "dry_run": True, "tasks": 1, "events": verbose, "artifacts": arts}
    assert _counts(tid) == (verbose, kept, arts)

    r = client.post(f"{API}/maintenance/log-cleanup", params={"dry_run": "false"})
    assert r.json()["events"] == verbose
    assert _counts(tid) == (0, kept, 0)
    # Reviews, approvals, diffs and the task itself are still there.
    assert client.get(f"{API}/reviews", params={"task_id": tid}).json()
    assert client.get(f"{API}/approvals", params={"task_id": tid}).json()[0]["status"] == "approved"
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(RunArtifact).where(RunArtifact.kind == "diff")) > 0
        assert s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "retention.purge")) == 1


def test_retention_respects_the_saved_setting_and_never_touches_active_tasks(client, project):
    tid = _finished_task(client, project)
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "waiting",
                                         "acceptance_criteria": ["ok"], "metadata_json": {"mock_scenario": "pass"}})
    active = r.json()["id"]
    client.post(f"{API}/tasks/{active}/start")
    drain()  # waits for final approval: not finished
    old = datetime.now(UTC) - timedelta(days=40)
    with session_scope() as s:
        s.execute(update(Task).values(updated_at=old))
    client.patch(f"{API}/settings", json={"log_retention_days": 60})
    with session_scope() as s:
        assert retention.purge_if_due(s)["events"] == 0
    client.patch(f"{API}/settings", json={"log_retention_days": 0})
    with session_scope() as s:
        assert retention.purge(s)["skipped"] == "keep forever"
    client.patch(f"{API}/settings", json={"log_retention_days": 30})
    with session_scope() as s:
        assert retention.purge_if_due(s)["tasks"] == 1
    assert _counts(tid)[0] == 0
    assert _counts(active)[0] > 0


# ---------------------------------------------------------------- observer
def test_observer_can_read_but_never_change_anything(client, project):
    from fastapi.testclient import TestClient

    from app.main import app

    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                           "acceptance_criteria": ["ok"]}).json()["id"]
    before = client.get(f"{API}/tasks/{tid}").json()
    with TestClient(app) as obs:
        obs.headers.update(OBSERVER)
        assert obs.get(f"{API}/me").json() == {"role": "observer"}
        assert obs.get(f"{API}/tasks/{tid}").status_code == 200
        assert obs.get(f"{API}/dashboard").status_code == 200
        assert obs.get(f"{API}/settings").status_code == 200
        writes = (("post", f"/tasks/{tid}/start", {}), ("patch", "/settings", {"log_retention_days": 7}),
                  ("post", "/projects", {"name": "x"}), ("post", "/maintenance/log-cleanup", None),
                  ("patch", f"/tasks/{tid}", {"title": "y"}))
        for method, path, body in writes:
            r = obs.request(method.upper(), f"{API}{path}", json=body)
            assert r.status_code == 403, (method, path, r.text)
        with obs.websocket_connect(f"{API}/ws/projects/{project['id']}?token=observer-token-1234567") as ws:
            assert ws is not None
    assert client.get(f"{API}/me").json() == {"role": "admin"}
    after = client.get(f"{API}/tasks/{tid}").json()
    assert after["title"] == "t" and after["state"] == before["state"]


def test_short_observer_token_is_ignored(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "observer_token", "short")
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        assert c.get(f"{API}/me", headers={"Authorization": "Bearer short"}).status_code == 401
        assert c.get(f"{API}/me", headers={"Authorization": "Bearer "}).status_code == 401


# ---------------------------------------------------------------- network allowlist
def test_domain_matching():
    allow = ["github.com", "*.githubusercontent.com"]
    assert domain_allowed("github.com", allow) and domain_allowed("GitHub.com:443", allow)
    assert domain_allowed("raw.githubusercontent.com", allow)
    assert not domain_allowed("githubusercontent.com", allow)
    assert not domain_allowed("evilgithub.com", allow) and not domain_allowed("github.com.evil.io", allow)
    assert not domain_allowed("api.github.com", allow) and not domain_allowed("", allow)


def test_sandbox_network_requests_follow_the_allowlist():
    ws = "/tmp"
    allow = ["pypi.org"]
    d = decide("SandboxNetworkAccess", {"host": "pypi.org"}, role="developer", workspace=ws, network_allowlist=allow)
    assert d.action == "allow"
    d = decide("SandboxNetworkAccess", {"host": "evil.io"}, role="developer", workspace=ws, network_allowlist=allow)
    assert d.action == "deny" and "allowlist" in d.reason
    d = decide("SandboxNetworkAccess", {"host": "pypi.org"}, role="reviewer", workspace=ws, network_allowlist=allow)
    assert d.action == "deny"
    # Web tools still need a human, allowlist or not.
    assert decide("WebFetch", {"url": "https://pypi.org"}, role="developer", workspace=ws,
                  network_allowlist=allow).action == "ask"


def test_claude_sandbox_gets_the_allowlist_for_developers_only(tmp_path, monkeypatch):
    import app.adapters.claude as claude
    from app.adapters._session import RunSession

    monkeypatch.setattr(claude, "sandbox_available", lambda: True)
    adapter = claude.ClaudeCodeAdapter({})
    sess = RunSession(run_id="1", role="developer", workspace=str(tmp_path))
    sess.network_allowlist = ["github.com", "api.anthropic.com"]
    opts = adapter._options(sess, session_id="s")
    assert opts.sandbox["network"]["allowedDomains"] == ["github.com", "api.anthropic.com"]
    rev = RunSession(run_id="2", role="reviewer", workspace=str(tmp_path))
    assert adapter._options(rev, session_id="s2").sandbox is None


def test_developer_context_carries_the_saved_allowlist(client, project, monkeypatch):
    import app.adapters.mock as mock

    seen = []
    original = mock.MockAgentAdapter.start_run

    async def spy(self, **kw):
        seen.append((kw["role"], kw["context"].get("network_allowlist")))
        return await original(self, **kw)

    monkeypatch.setattr(mock.MockAgentAdapter, "start_run", spy)
    client.patch(f"{API}/settings", json={"agent_network_allowlist": ["pypi.org"]})
    tid = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "net", "acceptance_criteria": ["ok"],
                                           "metadata_json": {"mock_scenario": "pass"}}).json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    assert ("developer", ["pypi.org"]) in seen
    assert all(allow is None for role, allow in seen if role == "reviewer")
