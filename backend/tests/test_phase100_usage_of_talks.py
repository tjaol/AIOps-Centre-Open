"""ADR-252: conversations, brainstorms, video summaries and the like are recorded in usage_records, for the cost
pages and the estimate of an account's quota, and stay outside the 24-hour caps and the projects' budgets."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.db import session_scope
from app.models import AgentInstance, Project, UsageRecord
from app.services import incubator, limits, platform_facts, quota, stats, usage_meter
from tests.conftest import drain

API = "/api/v1"


def _records() -> list[UsageRecord]:
    with session_scope() as s:
        return s.query(UsageRecord).order_by(UsageRecord.id).all()


def test_an_answer_is_recorded_with_its_project_and_account(client, project):
    client.post(f"{API}/conversations", json={"project_id": project["id"], "text": "只是问问"})
    drain()
    rows = [r for r in _records() if r.source == "chat"]
    assert rows and rows[0].project_id == project["id"] and rows[0].run_id is None
    assert rows[0].agent_instance_id and rows[0].source_accuracy == "simulated"   # Mock never counts


def test_a_brainstorm_is_recorded_as_one(client):
    r = client.post(f"{API}/brainstorms", json={"topic": "做什么好", "rounds": 1})
    assert r.status_code == 201, r.text
    drain()
    rows = _records()
    assert rows and {r.source for r in rows} == {"brainstorm"} and rows[0].project_id is None


def _spend(source: str, tokens: int, project_id: int | None) -> str:
    with session_scope() as s:
        agent = s.query(AgentInstance).filter_by(provider_id="claude_code").order_by(AgentInstance.id).first()
        s.expunge(agent)
    with usage_meter.metered(source, project_id):
        usage_meter.record(agent, "claude_code", {"model": "opus", "input_tokens": tokens, "output_tokens": 0,
                                                  "estimated_cost": 1.5, "source_accuracy": "reported"})
    return agent.id


def test_talks_show_in_the_cost_pages_and_the_quota_estimate_but_not_in_the_caps(client, project):
    agent = _spend("chat", 1000, project["id"])
    since = datetime.now(UTC) - timedelta(hours=1)
    with session_scope() as s:
        p = s.get(Project, project["id"])
        assert limits.usage_last_24h(s, "claude_code")["tokens_24h"] == 0
        assert limits.usage_last_24h(s, "claude_code")["cost_24h"] == 0
        assert limits.agent_tokens_24h(s, agent) == 0
        assert incubator.tokens_used(s, p, {}) == 0
        assert quota._tokens_since(s, agent, since) == 1000
        assert any("1,000 token（只记账" in line for line in platform_facts.usage_block(s))
        mine = next(r for r in stats.agent_stats(s, 7)["agents"] if r["agent_id"] == agent)
        assert mine["input_tokens"] == 1000
    today = [r for r in client.get(f"{API}/usage/daily?days=1").json()["rows"] if r["provider"] == "claude_code"][0]
    assert (today["tokens"], today["talk_tokens"], today["cost"]) == (1000, 1000, 1.5)
    assert int(client.get(f"{API}/usage?project_id={project['id']}").json()["rows"][0]["input_tokens"]) == 1000


def test_a_deleted_project_or_a_broken_database_does_not_lose_the_answer(client, monkeypatch):
    _spend("video", 5, 999_999)
    assert _records()[0].project_id is None

    def broken():
        raise OSError("gone")

    monkeypatch.setattr(usage_meter, "session_scope", broken)
    _spend_agent = AgentInstance(id="x", provider_id="codex")
    usage_meter.record(_spend_agent, "codex", {"input_tokens": 1})   # no exception


def test_the_source_ends_with_its_block():
    with pytest.raises(ValueError):
        with usage_meter.metered("video"):
            raise ValueError
    assert usage_meter._what.get() == ("chat", None)
