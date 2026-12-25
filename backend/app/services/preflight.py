"""Before you leave it running overnight (ADR-099): one list of what will and will not happen by itself.

Only reads what exists (agents, settings, tasks, approvals); changes nothing. Each check is ok (green),
warn (it will still run, but something is missing) or bad (nothing will run).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentInstance, Approval, Task
from app.services import notify, runtime_settings, waiting
from app.services.assignment import parse_work_hours
from app.services.tasks import auto_starts, on_hold, scheduled_at

UNDER_WAY = ("queued", "running", "reviewing", "rework", "awaiting_tool_approval")


def _check(key: str, level: str, **values: Any) -> dict[str, Any]:
    return {"key": key, "level": level, "values": values}


def preflight(db: Session, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    s = get_settings()
    checks = []

    hold = on_hold(db)
    checks.append(_check("hold", "bad" if hold else "ok"))

    agents = [a for a in db.scalars(select(AgentInstance).where(AgentInstance.enabled.is_(True)))
              if a.health != "unhealthy"]
    devs = {a.provider_id for a in agents if "develop" in (a.capabilities or [])}
    revs = {a.provider_id for a in agents if "review" in (a.capabilities or [])}
    # Cross-provider review needs a reviewer from another provider than the developer.
    paired = any(r != d for d in devs for r in revs)
    mock = [a.id for a in agents if a.adapter == "mock"]
    checks.append(_check("agents", "ok" if paired else "bad", n=len(agents), mock=" ".join(mock)))
    if mock:
        checks.append(_check("mock_agents", "warn", ids=" ".join(mock)))

    # ADR-108: accounts limited to working hours (e.g. Claude A only at night).
    windows = [f"{a.id} {(a.config_json or {}).get('work_hours')}" for a in agents
               if parse_work_hours((a.config_json or {}).get("work_hours"))]
    if windows:
        checks.append(_check("work_hours", "ok", list="，".join(windows)))

    limited = {a: u for a, u in waiting.limited_until(db, now).items() if u > now.isoformat()}
    if limited:
        checks.append(_check("limited", "warn", ids=" ".join(sorted(limited)), until=max(limited.values())[:16]))

    counts: dict[str, int] = {st: int(n) for st, n in db.execute(select(Task.state, func.count()).group_by(Task.state))}
    under_way = sum(int(counts.get(st, 0)) for st in UNDER_WAY)
    ready = list(db.scalars(select(Task).where(Task.state == "ready")))
    scheduled = sum(1 for t in ready if scheduled_at(t) is not None)
    chained = sum(1 for t in ready if auto_starts(t) and scheduled_at(t) is None)
    work = under_way + scheduled + chained
    checks.append(_check("work", "ok" if work else "warn", under_way=under_way, scheduled=scheduled, chained=chained))

    pending = int(db.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending")) or 0)
    if pending:
        checks.append(_check("approvals", "warn", n=pending))
    failed = int(counts.get("failed", 0))
    if failed:
        checks.append(_check("failed", "warn", n=failed))

    retries = int(runtime_settings.get(db, "task_auto_retries"))
    checks.append(_check("auto_retries", "ok" if retries > 0 else "warn", n=retries))
    checks.append(_check("limit_wait", "ok", minutes=s.provider_limit_wait_minutes, tries=s.provider_limit_max_tries))
    pushing = notify.enabled(db)
    checks.append(_check("push", "ok" if pushing else "warn"))
    quiet = str(runtime_settings.get(db, "push_quiet_hours"))
    if quiet and pushing:
        checks.append(_check("quiet", "ok", window=quiet))
    push_at = str(runtime_settings.get(db, "digest_push_at"))
    checks.append(_check("digest", "ok" if pushing and push_at else "warn",
                         at=push_at, tz=runtime_settings.get(db, "digest_timezone")))

    worst = "bad" if any(c["level"] == "bad" for c in checks) else \
        "warn" if any(c["level"] == "warn" for c in checks) else "ok"
    return {"level": worst, "checks": checks}
