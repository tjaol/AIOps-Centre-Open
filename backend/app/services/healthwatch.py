"""Check every enabled real agent every half hour (ADR-118), so an expired login or a missing CLI shows up
(and the scheduler stops picking that agent) before a task fails on it at night.

The checks are local (CLI present, credentials configured); they spend no tokens. One worker at a time
does it, and a row in app_settings keeps several workers from repeating it within the interval.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.adapters.registry import get_adapter
from app.config import get_settings
from app.models import AgentInstance, AppSetting

log = logging.getLogger("aiops.healthwatch")
KEY = "agent_health_checked_at"   # internal row; not an editable setting
INTERVAL = timedelta(minutes=30)


def check_if_due(db: Session, now: datetime | None = None) -> dict[str, str]:
    now = now or datetime.now(UTC)
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(7, 5)")):
        return {}
    row = db.get(AppSetting, KEY)
    try:
        if row is not None and datetime.fromisoformat(str(row.value)) > now - INTERVAL:
            return {}
    except ValueError:
        pass
    out: dict[str, str] = {}
    fallback = get_settings().real_agent_fallback == "mock"
    for agent in db.scalars(select(AgentInstance).where(AgentInstance.enabled.is_(True),
                                                        AgentInstance.adapter != "mock")):
        try:
            result = asyncio.run(get_adapter(agent).check_health())
        except Exception as exc:  # noqa: BLE001 - a broken adapter is itself the finding
            result = {"status": "unhealthy", "detail": f"health check failed: {type(exc).__name__}"}
        ok = result.get("status") == "healthy"
        health = "healthy" if ok else ("degraded" if fallback else "unhealthy")
        if health != agent.health:
            log.warning("agent %s health %s -> %s", agent.id, agent.health, health)
        agent.health = health
        agent.health_detail = str(result.get("detail", ""))[:1000]
        out[agent.id] = health
    if row is None:
        db.add(AppSetting(key=KEY, value=now.isoformat(), updated_by="system"))
    else:
        row.value = now.isoformat()
    return out
