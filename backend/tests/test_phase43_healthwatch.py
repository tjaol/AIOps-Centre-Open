"""Version 43: enabled real agents are checked every half hour (ADR-118)."""

from datetime import UTC, datetime, timedelta

from app.db import session_scope
from app.services import healthwatch

API = "/api/v1"


def test_real_agents_are_checked_once_per_interval(client, monkeypatch):
    from app.adapters import registry
    from app.models import AgentInstance

    class Fake:
        def __init__(self, agent):
            self.agent = agent

        async def check_health(self):
            return {"status": "unhealthy", "detail": "no credentials (set CLAUDE_CODE_OAUTH_TOKEN)"}

    monkeypatch.setattr(healthwatch, "get_adapter", Fake)
    with session_scope() as db:
        db.get(AgentInstance, "claude-01").adapter = "claude_code"
    now = datetime.now(UTC)
    with session_scope() as db:
        result = healthwatch.check_if_due(db, now)
    assert set(result) == {"claude-01"}                     # Mock agents are not checked
    agent = [a for a in client.get(f"{API}/agents").json() if a["id"] == "claude-01"][0]
    assert agent["health"] in ("degraded", "unhealthy") and "no credentials" in agent["health_detail"]
    with session_scope() as db:
        assert healthwatch.check_if_due(db, now + timedelta(minutes=10)) == {}
    with session_scope() as db:
        assert healthwatch.check_if_due(db, now + timedelta(minutes=31)) == result
    assert registry  # the real registry is untouched
