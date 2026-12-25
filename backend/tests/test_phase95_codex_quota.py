"""Version 95: a Codex account's plan quota is read and shown too, without changing who gets work (ADR-235)."""

import json
import time
from datetime import UTC, datetime, timedelta

from app.adapters.codex import rate_limit_rows
from app.db import session_scope
from app.models import AgentInstance
from app.services import quota
from tests.test_adapters import fake_codex, run  # noqa: F401

API = "/api/v1"


def test_windows_are_named_by_their_length_not_their_place():
    def names(primary, secondary):
        return [r["kind"] for r in rate_limit_rows({"rateLimits": {"primary": primary, "secondary": secondary}})]

    def w(mins):
        return {"usedPercent": 10, "windowDurationMins": mins, "resetsAt": None}

    assert names(w(300), w(10080)) == ["five_hour", "seven_day"]
    assert names(w(10080), None) == ["seven_day"]   # a plan with a weekly window alone
    assert names(w(43200), w(180)) == ["30d", "3h"]
    assert names(w(None), w(None)) == ["five_hour", "seven_day"]
    assert rate_limit_rows({"rateLimits": {"primary": None, "secondary": None}}) == [] == rate_limit_rows(None)


def test_codex_reads_its_plan_usage_without_starting_a_thread(fake_codex):  # noqa: F811
    make, transcript, ws = fake_codex
    adapter = make("developer")
    assert run(adapter.read_usage()) == []   # an API key login has no plan windows
    reset = int(time.time()) + 3600
    with open(f"{adapter._codex_home()}/rate_limits.json", "w") as f:
        json.dump({"primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": reset},
                   "secondary": {"usedPercent": 43, "windowDurationMins": 10080, "resetsAt": reset + 86400}}, f)
    assert run(adapter.read_usage()) == [{"kind": "five_hour", "percent": 12.0, "resets_at": reset},
                                         {"kind": "seven_day", "percent": 43.0, "resets_at": reset + 86400}]
    sent = [t["data"]["method"] for t in transcript() if t["kind"] == "in" and "method" in t["data"]]
    assert "account/rateLimits/read" in sent and "thread/start" not in sent
    assert not [t for t in transcript() if t["kind"] == "violation"]


def _probe(monkeypatch, rows):
    import app.adapters.registry as registry

    class Fake:
        async def read_usage(self):
            return rows

    monkeypatch.setattr(registry, "get_adapter", lambda agent, *a, **k: Fake())
    with session_scope() as s:
        a = s.get(AgentInstance, "codex-01")
        a.adapter, a.health, a.enabled = "codex", "healthy", True
    return quota.probe_if_due()


def test_the_dashboard_shows_codex_quota_and_dispatch_does_not_use_it(client, monkeypatch):
    reset = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    assert _probe(monkeypatch, [{"kind": "seven_day", "percent": 98.0, "resets_at": reset}]) == ["codex-01"]
    shown = next(a for a in client.get(f"{API}/dashboard").json()["agents"] if a["id"] == "codex-01")["quota"]
    assert (shown["left_pct"], shown["window"], shown["source"]) == (2, "seven_day", "real")
    with session_scope() as s:
        a = s.get(AgentInstance, "codex-01")
        assert quota.low(s, a, "developer") == "" and quota.left(s, a) is None
        assert quota.bucket(s, a) == quota.UNKNOWN_BUCKET


def test_an_api_key_login_says_why_there_is_no_number(client, monkeypatch):
    assert _probe(monkeypatch, []) == ["codex-01"]
    shown = next(a for a in client.get(f"{API}/dashboard").json()["agents"] if a["id"] == "codex-01")["quota"]
    assert shown["left_pct"] is None and "API key" in shown["probe_error"]
    with session_scope() as s:
        assert not quota.probe_due(s.get(AgentInstance, "codex-01"), datetime.now(UTC) + timedelta(hours=1))


def test_the_refresh_button_reads_the_account_now(client, monkeypatch):
    """ADR-246: whatever the 15-minute / 6-hour wait says, and a failed read keeps the last number."""
    import app.adapters.registry as registry

    reset = int((datetime.now(UTC) + timedelta(days=2)).timestamp())
    assert _probe(monkeypatch, []) == ["codex-01"] and quota.probe_if_due() == []   # now waits 6 hours
    answer = {"rows": [{"kind": "seven_day", "percent": 43.0, "resets_at": reset}]}

    class Fake:
        async def read_usage(self):
            if "error" in answer:
                raise RuntimeError(answer["error"])
            return answer["rows"]

    monkeypatch.setattr(registry, "get_adapter", lambda agent, *a, **k: Fake())
    got = client.post(f"{API}/agents/codex-01/quota/refresh")
    assert got.status_code == 200 and (got.json()["left_pct"], got.json()["probe_error"]) == (57, "")
    answer["error"] = "no network"
    got = client.post(f"{API}/agents/codex-01/quota/refresh").json()
    assert got["left_pct"] == 57 and "no network" in got["probe_error"]
    assert client.post(f"{API}/agents/claude-01/quota/refresh").status_code == 400   # a mock has no quota
    assert client.post(f"{API}/agents/nobody/quota/refresh").status_code == 404
