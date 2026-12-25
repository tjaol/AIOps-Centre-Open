"""Per-agent performance over a time window (ADR-042): what each agent did and how it went.

Only facts the platform records itself: run outcomes and durations, review verdicts, reported tokens.
Mock and degraded runs are counted separately so a demo never makes an agent look better or worse.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, AgentRun, Review, UsageRecord


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def agent_stats(db: Session, days: int = 30, now: datetime | None = None) -> dict[str, Any]:
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    rows: dict[str, dict[str, Any]] = {}
    for a in db.scalars(select(AgentInstance).order_by(AgentInstance.id)):
        rows[a.id] = {
            "agent_id": a.id, "provider_id": a.provider_id, "display_name": a.display_name,
            "runs": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "running": 0,
            "mock_runs": 0, "degraded_runs": 0, "by_role": defaultdict(int),
            "durations": [], "reviews_given": defaultdict(int), "first_reviews": 0, "first_review_passes": 0,
            "changes_requested_received": 0, "input_tokens": 0, "output_tokens": 0,
        }

    for run in db.scalars(select(AgentRun).where(AgentRun.started_at >= since)):
        r = rows.get(run.agent_instance_id)
        if r is None:
            continue
        r["runs"] += 1
        r[run.status if run.status in ("succeeded", "failed", "cancelled", "running") else "failed"] += 1
        r["by_role"][run.role] += 1
        if run.adapter == "mock":
            r["mock_runs"] += 1
        if run.degraded_reason:
            r["degraded_runs"] += 1
        if run.finished_at is not None and run.status == "succeeded":
            r["durations"].append((run.finished_at - run.started_at).total_seconds())

    for rev in db.scalars(select(Review).where(Review.created_at >= since)):
        if rev.reviewer_agent_id in rows:
            rows[rev.reviewer_agent_id]["reviews_given"][rev.verdict] += 1
        dev = rows.get(rev.developer_agent_id)
        if dev is not None:
            if rev.cycle == 1:
                dev["first_reviews"] += 1
                dev["first_review_passes"] += rev.verdict == "pass"
            if rev.verdict == "changes_requested":
                dev["changes_requested_received"] += 1

    payer = func.coalesce(AgentRun.agent_instance_id, UsageRecord.agent_instance_id)   # ADR-252
    usage = db.execute(
        select(payer, func.sum(UsageRecord.input_tokens), func.sum(UsageRecord.output_tokens))
        .outerjoin(AgentRun, AgentRun.id == UsageRecord.run_id)
        .where(UsageRecord.created_at >= since, UsageRecord.source_accuracy != "simulated")
        .group_by(payer)
    ).all()
    for agent_id, tin, tout in usage:
        if agent_id in rows:
            rows[agent_id]["input_tokens"] = int(tin or 0)
            rows[agent_id]["output_tokens"] = int(tout or 0)

    out = []
    for r in rows.values():
        durations = sorted(r.pop("durations"))
        out.append({
            **r,
            "by_role": dict(r["by_role"]), "reviews_given": dict(r["reviews_given"]),
            "success_rate": _rate(r["succeeded"], r["succeeded"] + r["failed"]),
            "first_review_pass_rate": _rate(r["first_review_passes"], r["first_reviews"]),
            "median_run_seconds": round(durations[len(durations) // 2], 1) if durations else None,
        })
    return {"days": days, "since": since.isoformat(), "agents": out}
