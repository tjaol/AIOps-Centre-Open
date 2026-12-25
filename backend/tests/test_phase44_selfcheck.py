"""Version 44: one-click self-check of the platform itself (ADR-128)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.db import session_scope
from app.models import AgentInstance, AppSetting
from app.services import selfcheck

API = "/api/v1"


def _run(client):
    r = client.get(f"{API}/selfcheck")
    assert r.status_code == 200, r.text
    body = r.json()
    return body["level"], body["checks"]


def _by_key(checks):
    out: dict[str, list[dict]] = {}
    for c in checks:
        out.setdefault(c["key"], []).append(c)
    return out


def test_fresh_install_names_mock_agents_and_missing_worker(client):
    level, checks = _run(client)
    c = _by_key(checks)
    assert c["db"][0]["level"] == "ok" and c["db"][0]["values"]["rev"] != "?"
    assert c["workers"][0]["level"] == "bad" and c["workers"][0]["values"]["n"] == 0   # no worker in tests
    mock = {x["values"]["id"]: x for x in c["agent_mock"]}
    assert mock and all(x["level"] == "warn" for x in mock.values())
    assert mock["codex-01"]["values"]["login"] == "codex" and mock["codex-01"]["values"]["real"] == "codex"
    assert mock["claude-01"]["values"]["login"] == "claude"
    assert c["cross_review"][0]["level"] == "warn"
    assert c["admin_token"][0]["level"] == "ok"
    assert c["disk"][0]["level"] in ("ok", "warn", "bad") and "free_gb" in c["disk"][0]["values"]
    assert level == "bad"
    # Secrets are never part of the answer.
    assert "test-token-123456" not in str(checks)


def test_live_worker_counts_and_old_rows_are_dropped(client):
    now = datetime.now(UTC)
    with session_scope() as db:
        selfcheck.worker_seen(db, "host:1", now)
        db.add(AppSetting(key="worker_seen:gone:2", value=(now - timedelta(days=2)).isoformat(),
                          updated_by="system", updated_at=now - timedelta(days=2)))
        db.add(AppSetting(key="worker_seen:stale:3", value=(now - timedelta(minutes=10)).isoformat(),
                          updated_by="system"))
    with session_scope() as db:
        selfcheck.worker_seen(db, "host:1", now)          # second call also prunes
        assert db.get(AppSetting, "worker_seen:gone:2") is None
        assert selfcheck.live_workers(db, now) == 1
    _, checks = _run(client)
    w = _by_key(checks)["workers"][0]
    assert w["values"]["n"] == 1 and w["level"] == "warn"   # fewer workers than enabled agents
    # Worker rows never show up as editable settings.
    assert not any(k.startswith("worker_seen") for k in client.get(f"{API}/settings").json()["editable"])


def test_a_worker_that_stopped_is_not_counted_and_one_image_is_built_once(client, monkeypatch):
    """A safe rebuild on Dec 23 said 6 workers: the 4 new ones and 2 it had just stopped. The same rebuild replaced
    api and worker although nothing had changed, because both built the one image, each with its own label."""
    import signal

    from app.workers import worker

    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, fn: handlers.setdefault(sig, fn))
    monkeypatch.setattr(worker, "_Housekeeper", _StoppedAtOnce(handlers))
    with session_scope() as db:
        selfcheck.worker_seen(db, "other:1")
    worker.main()
    with session_scope() as db:
        assert selfcheck.live_workers(db) == 1   # the other one; this one said goodbye

    compose = (Path(__file__).parents[2] / "docker-compose.yml").read_text(encoding="utf-8")
    assert compose.count("    build: ./backend\n") == 1 and compose.count("image: aiops-centre-backend:local") == 2


class _StoppedAtOnce:
    """Stands in for the housekeeper: reports the worker once, then the container is stopped."""

    def __init__(self, handlers):
        self.handlers = handlers

    def __call__(self, worker_id, *args, **kwargs):
        self.worker_id = worker_id
        return self

    def start(self):
        import signal
        with session_scope() as db:
            selfcheck.worker_seen(db, self.worker_id)
            assert selfcheck.live_workers(db) == 2
        self.handlers[signal.SIGTERM]()

    def join(self, timeout=None):
        pass


def test_real_agent_without_login_is_bad_with_login_command(client):
    with session_scope() as db:
        a = db.get(AgentInstance, "claude-01")
        a.adapter = "claude_code"
    level, checks = _run(client)
    real = [c for c in checks if c["key"] == "agent"]
    assert len(real) == 1 and real[0]["values"]["id"] == "claude-01"
    assert real[0]["level"] == "bad" and real[0]["values"]["login"] == "claude"
    assert real[0]["values"]["detail"]
    assert any(c["key"] == "usage_limits" for c in checks)
    with session_scope() as db:
        assert db.get(AgentInstance, "claude-01").health in ("degraded", "unhealthy")


def test_default_admin_token_is_bad(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "admin_token", "change-me")
    with session_scope() as db:
        checks = selfcheck.selfcheck(db)["checks"]
    assert _by_key(checks)["admin_token"][0]["level"] == "bad"


def test_login_command_for_second_claude_account():
    a = AgentInstance(id="claude-02", provider_id="claude_code", display_name="B", adapter="mock",
                      config_json={"credential_env": "CLAUDE_CODE_OAUTH_TOKEN_B"})
    assert selfcheck.login_command(a) == "claude-b"
