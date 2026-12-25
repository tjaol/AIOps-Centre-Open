"""Self-check (ADR-128): is the platform itself healthy, and what to do about each thing that is not.

"Before you leave" (preflight, ADR-099) asks whether tonight's work will run by itself; this asks whether
the machinery is in order: database, workers, each agent (Mock or real, login valid), key .env settings,
disk. Each check is ok / warn / bad with values; the browser words it and adds the fix. Real agents are
asked the same local question as the Agent centre's "Check" (CLI present, login valid): no tokens spent.
Nothing is changed except each agent's health, exactly as that "Check" button does.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentInstance, AppSetting, Job
from app.services import agent_health, notify, runtime_settings

WORKER_KEY = "worker_seen:"          # one internal app_settings row per worker process
WORKER_FRESH = timedelta(minutes=3)  # workers write their row every minute
QUEUE_STUCK = timedelta(minutes=5)
DEFAULT_TOKENS = ("change-me", "change-me-to-a-long-random-string")
AGENT_TIMEOUT = 40.0


def worker_seen(db: Session, worker_id: str, now: datetime | None = None) -> None:
    """Called by each worker about once a minute; also drops rows of workers gone for a day."""
    now = now or datetime.now(UTC)
    key = (WORKER_KEY + worker_id)[:64]
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=now.isoformat(), updated_by="system"))
    else:
        row.value = now.isoformat()
        row.updated_at = now
    db.execute(delete(AppSetting).where(AppSetting.key.startswith(WORKER_KEY),
                                        AppSetting.updated_at < now - timedelta(days=1)))


def worker_gone(db: Session, worker_id: str) -> None:
    """It stopped in good order: a safe rebuild must not count it as one of the new version's workers."""
    db.execute(delete(AppSetting).where(AppSetting.key == (WORKER_KEY + worker_id)[:64]))


def live_workers(db: Session, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    n = 0
    for row in db.scalars(select(AppSetting).where(AppSetting.key.startswith(WORKER_KEY))):
        try:
            if datetime.fromisoformat(str(row.value)) > now - WORKER_FRESH:
                n += 1
        except ValueError:
            pass
    return n


def login_command(agent: AgentInstance) -> str:
    """The scripts/agent-login.sh argument that sets up this agent's login."""
    if agent.provider_id == "codex":
        return "codex"
    if agent.provider_id == "claude_code":
        env = str((agent.config_json or {}).get("credential_env") or "")
        return "claude-b" if env.endswith("_B") else "claude"
    return ""


def _check(key: str, level: str, **values: Any) -> dict[str, Any]:
    return {"key": key, "level": level, "values": values}


async def _probe(agents: list[AgentInstance], fresh: bool = False) -> list[dict[str, Any]]:
    async def one(a: AgentInstance) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(agent_health.check(a, fresh=fresh), AGENT_TIMEOUT)
        except TimeoutError:
            return {"status": "unhealthy", "detail": f"no answer within {int(AGENT_TIMEOUT)} s"}
        except Exception as exc:  # noqa: BLE001 - a broken adapter is itself the finding
            return {"status": "unhealthy", "detail": f"health check failed: {type(exc).__name__}: {exc}"}
    return list(await asyncio.gather(*(one(a) for a in agents)))


def selfcheck(db: Session, now: datetime | None = None, *, fresh: bool = False) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    s = get_settings()
    checks: list[dict[str, Any]] = []

    # 1. Database (if it were down this request would already have failed; report how quick it is).
    t0 = time.monotonic()
    db.execute(text("SELECT 1"))
    ms = round((time.monotonic() - t0) * 1000)
    rev = db.execute(text("SELECT version_num FROM alembic_version")).scalar() or "?"
    checks.append(_check("db", "ok" if ms < 500 else "warn", ms=ms, rev=rev))

    # 2. Workers: they run every task. None alive = nothing moves.
    agents = list(db.scalars(select(AgentInstance).where(AgentInstance.enabled.is_(True)).order_by(AgentInstance.id)))
    workers = live_workers(db, now)
    want = max(1, len(agents))
    checks.append(_check("workers", "bad" if workers == 0 else "warn" if workers < want else "ok",
                         n=workers, want=want))
    stuck = int(db.scalar(select(func.count()).select_from(Job).where(
        Job.status == "queued", Job.run_after < now - QUEUE_STUCK)) or 0)
    if stuck:
        checks.append(_check("queue", "bad" if workers == 0 else "warn", n=stuck))

    # 3. Agents: Mock or real; real ones are asked (agent_health: once a minute, unless `fresh`).
    real = [a for a in agents if a.adapter != "mock"]
    results = asyncio.run(_probe(real, fresh)) if real else []
    fallback = s.real_agent_fallback == "mock"
    healthy_real: list[AgentInstance] = []
    for a, r in zip(real, results, strict=True):
        ok = r.get("status") == "healthy"
        a.health = "healthy" if ok else ("degraded" if fallback else "unhealthy")
        a.health_detail = str(r.get("detail", ""))[:1000]
        if r.get("version"):
            a.version = str(r["version"])[:100]
        if ok:
            healthy_real.append(a)
        checks.append(_check("agent", "ok" if ok else "bad", id=a.id, name=a.display_name, adapter=a.adapter,
                             # The reason is the last part ("…; no credentials (set …)"); versions are noise here.
                             detail=str(r.get("detail", "")).split("; ")[-1][:300], login=login_command(a),
                             fallback="mock" if (fallback and not ok) else ""))
    for a in agents:
        if a.adapter == "mock":
            checks.append(_check("agent_mock", "warn", id=a.id, name=a.display_name, login=login_command(a),
                                 real={"claude_code": "claude_code", "codex": "codex"}.get(a.provider_id, "")))
    if not agents:
        checks.append(_check("no_agents", "bad"))
    providers = {a.provider_id for a in healthy_real}
    if real or agents:
        checks.append(_check("cross_review", "ok" if len(providers) >= 2 else "warn", n=len(providers)))

    # 4. Key settings from .env (values never returned).
    tok = s.admin_token
    checks.append(_check("admin_token", "bad" if tok in DEFAULT_TOKENS else "warn" if len(tok) < 16 else "ok",
                         length=len(tok)))
    if s.observer_token and len(s.observer_token) < 16:
        checks.append(_check("observer_token", "warn"))
    checks.append(_check("push", "ok" if notify.enabled(db) else "warn"))
    if real:
        claude, codex, usd = (runtime_settings.get(db, k) for k in
                              ("daily_token_limit_claude_code", "daily_token_limit_codex", "daily_cost_limit_usd"))
        checks.append(_check("usage_limits", "ok" if claude or codex or usd else "warn",
                             claude=claude, codex=codex, usd=usd))
    checks.append(_check("concurrency", "ok", project=runtime_settings.get(db, "project_max_active_runs"),
                         total=runtime_settings.get(db, "global_max_active_runs")))

    # 5. Workspace disk: every task clones its repository here.
    root = s.workspace_root
    try:
        os.makedirs(root, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=root, prefix=".selfcheck-"):
            pass
        free_gb = round(shutil.disk_usage(root).free / 1024**3, 1)
        checks.append(_check("disk", "bad" if free_gb < 2 else "warn" if free_gb < 10 else "ok", free_gb=free_gb))
    except OSError as exc:
        checks.append(_check("disk_write", "bad", path=root, error=str(exc)[:200]))

    worst = "bad" if any(c["level"] == "bad" for c in checks) else \
        "warn" if any(c["level"] == "warn" for c in checks) else "ok"
    return {"level": worst, "checks": checks, "checked_at": now.isoformat()}
