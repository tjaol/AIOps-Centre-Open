"""What happened while you were away (ADR-073): one summary of the last N hours, read from the event log.

Everything comes from rows that already exist (task events, runs, usage, approvals); nothing is estimated.
The same data is shown on the overview and exported as Markdown for a morning read or a chat message.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentRun, Approval, AppSetting, Task, TaskEvent, UsageRecord

log = logging.getLogger("aiops.digest")
LAST_SENT_KEY = "digest_last_sent"   # internal row in app_settings; not one of the editable settings

MAX_ITEMS = 50
COUNTED = ("task.created", "task.auto_started", "task.auto_retried", "review.finding_created",
           # ADR-091: what the platform handled by itself overnight.
           "task.auto_resumed", "task.failover", "task.rebalanced", "task.scheduled_started")


def digest(db: Session, hours: int = 24, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    since = now - timedelta(hours=hours)
    in_window = TaskEvent.created_at >= since

    counts = {k: 0 for k in COUNTED}
    for kind, n in db.execute(select(TaskEvent.event_type, func.count()).where(in_window,
                                                                               TaskEvent.event_type.in_(COUNTED))
                              .group_by(TaskEvent.event_type)):
        counts[kind] = int(n)
    verdicts: dict[str, int] = {}
    for ev in db.scalars(select(TaskEvent).where(in_window, TaskEvent.event_type == "review.verdict")):
        v = str(ev.payload.get("verdict") or "unknown")
        verdicts[v] = verdicts.get(v, 0) + 1

    delivered = []
    for ev, title in db.execute(select(TaskEvent, Task.title).join(Task, Task.id == TaskEvent.task_id)
                                .where(in_window, TaskEvent.event_type == "task.delivered")
                                .order_by(TaskEvent.id).limit(MAX_ITEMS)):
        p = ev.payload
        delivered.append({"task_id": ev.task_id, "title": title, "at": ev.created_at.isoformat(),
                          "merge_commit_sha": p.get("merge_commit_sha"), "pull_request_url": p.get("pull_request_url")})

    # Tasks that went wrong in the window and are still failed or blocked now (a retried one is not listed).
    stuck_ids = select(TaskEvent.task_id).where(
        in_window, TaskEvent.event_type == "task.state_changed",
        TaskEvent.payload["to"].astext.in_(("failed", "blocked")))
    stuck = [{"task_id": t.id, "title": t.title, "state": t.state, "reason": t.state_reason[:300]}
             for t in db.scalars(select(Task).where(Task.id.in_(stuck_ids), Task.state.in_(("failed", "blocked")))
                                 .order_by(Task.id).limit(MAX_ITEMS))]

    agents = []
    run_window = func.coalesce(AgentRun.finished_at, AgentRun.started_at) >= since
    usage = (select(UsageRecord.run_id, func.sum(UsageRecord.input_tokens).label("i"),
                    func.sum(UsageRecord.output_tokens).label("o"), func.sum(UsageRecord.estimated_cost).label("c"))
             .group_by(UsageRecord.run_id).subquery())
    for agent, runs, ok, failed, i, o, c in db.execute(
            select(AgentRun.agent_instance_id, func.count(),
                   func.count().filter(AgentRun.status == "succeeded"),
                   func.count().filter(AgentRun.status == "failed"),
                   func.sum(usage.c.i), func.sum(usage.c.o), func.sum(usage.c.c))
            .outerjoin(usage, usage.c.run_id == AgentRun.id)
            .where(run_window).group_by(AgentRun.agent_instance_id).order_by(AgentRun.agent_instance_id)):
        agents.append({"agent_id": agent, "runs": int(runs), "succeeded": int(ok), "failed": int(failed),
                       "tokens": int((i or 0) + (o or 0)), "cost_usd": round(float(c), 4) if c is not None else None})

    from app.services.tasks import scheduled_at, scheduled_ready

    upcoming = sorted(({"task_id": t.id, "title": t.title, "start_at": at.isoformat()}
                       for t in db.scalars(scheduled_ready())
                       if (at := scheduled_at(t)) is not None), key=lambda x: str(x["start_at"]))[:MAX_ITEMS]

    return {
        "hours": hours, "since": since.isoformat(), "until": now.isoformat(),
        "auto_resumed": counts["task.auto_resumed"], "failovers": counts["task.failover"] + counts["task.rebalanced"],
        "scheduled_started": counts["task.scheduled_started"], "upcoming": upcoming,
        "delivered": delivered, "stuck": stuck,
        "created": counts["task.created"], "auto_started": counts["task.auto_started"],
        "auto_retried": counts["task.auto_retried"], "findings": counts["review.finding_created"],
        "review_verdicts": verdicts, "agents": agents,
        "pending_approvals": int(db.scalar(select(func.count()).select_from(Approval)
                                           .where(Approval.status == "pending")) or 0),
    }


def span(hours: int) -> str:
    """"24 小时", or "7 天" for whole days beyond two (ADR-101)."""
    return f"{hours // 24} 天" if hours >= 48 and hours % 24 == 0 else f"{hours} 小时"


def to_markdown(d: dict[str, Any], base_url: str = "") -> str:
    """The digest as Markdown, in Chinese like the rest of the reports."""
    base = base_url.rstrip("/")
    link = (lambda tid: f"[#{tid}]({base}/tasks/{tid})") if base else (lambda tid: f"#{tid}")
    sched, resumed, moved = d.get("scheduled_started", 0), d.get("auto_resumed", 0), d.get("failovers", 0)
    lines = [f"# AI Ops Centre：过去 {span(d['hours'])}", "",
             f"{d['since'][:16].replace('T', ' ')} 到 {d['until'][:16].replace('T', ' ')}（UTC）", "",
             f"- 合并 / 交付：{len(d['delivered'])} 个任务",
             f"- 仍然失败或阻塞：{len(d['stuck'])} 个",
             f"- 等你审批：{d['pending_approvals']} 个",
             f"- 新建任务 {d['created']} 个，自动开始 {d['auto_started']} 次（定时 {sched} 次），"
             f"自动重试 {d['auto_retried']} 次，额度恢复后继续 {resumed} 次，换 Agent 接手 {moved} 次",
             "- 审核结论：" + ("，".join(f"{k} {v}" for k, v in sorted(d["review_verdicts"].items())) or "无")
             + f"；提出问题 {d['findings']} 条", ""]
    if d["delivered"]:
        lines += ["## 已完成", ""]
        for x in d["delivered"]:
            where = x["pull_request_url"] or (x["merge_commit_sha"] or "")[:10]
            lines.append(f"- {link(x['task_id'])} {x['title']}" + (f"（{where}）" if where else ""))
        lines.append("")
    if d["stuck"]:
        lines += ["## 需要你处理", ""]
        for x in d["stuck"]:
            why = f"，{x['reason']}" if x["reason"] else ""
            lines.append(f"- {link(x['task_id'])} {x['title']}：{x['state']}{why}")
        lines.append("")
    if d.get("upcoming"):
        lines += ["## 接下来定时开始", ""]
        for x in d["upcoming"]:
            lines.append(f"- {link(x['task_id'])} {x['title']}：{x['start_at'][:16].replace('T', ' ')}（UTC）")
        lines.append("")
    if d["agents"]:
        lines += ["## 各 Agent", "", "| Agent | Run | 成功 | 失败 | Token | 费用（美元） |",
                  "|---|---|---|---|---|---|"]
        for a in d["agents"]:
            cost = "—" if a["cost_usd"] is None else f"{a['cost_usd']:.2f}"
            lines.append(f"| {a['agent_id']} | {a['runs']} | {a['succeeded']} | {a['failed']} "
                         f"| {a['tokens']:,} | {cost} |")
        lines.append("")
    return "\n".join(lines)


def _push_time(session: Session) -> tuple[int, int] | None:
    from app.services import runtime_settings

    # Settings page first, then DIGEST_PUSH_AT (ADR-100).
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(runtime_settings.get(session, "digest_push_at")))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _zone(session: Session) -> ZoneInfo:
    from app.services import runtime_settings

    name = str(runtime_settings.get(session, "digest_timezone"))
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("digest time zone %r is not a time zone; using UTC", name)
        return ZoneInfo("UTC")


def push_message(d: dict[str, Any]) -> dict[str, Any]:
    """A short message for a phone: the numbers, then the stuck tasks (titles only), then a link."""
    base = get_settings().notify_base_url.rstrip("/")
    head = f"AI Ops Centre：过去 {span(d['hours'])}"
    lines = [f"合并 {len(d['delivered'])} · 卡住 {len(d['stuck'])} · 待审批 {d['pending_approvals']} · "
             f"自动重试 {d['auto_retried']}"]
    if d.get("upcoming"):
        lines[0] += f" · 定时待开始 {len(d['upcoming'])}"
    lines += [f"✗ #{x['task_id']} {x['title']}" for x in d["stuck"][:5]]
    lines += [f"✓ #{x['task_id']} {x['title']}" for x in d["delivered"][-5:]]
    body = "\n".join(lines)
    return {"title": head, "body": body, "url": base or None, "event": "digest", "text": f"{head}\n{body}\n{base}",
            "content": f"{head}\n{body}\n{base}", "group": "AI Ops Centre"}


def push_if_due(session: Session, now: datetime | None = None) -> bool:
    """Called by every worker about once a minute (ADR-075). Sends at most once per local day, after the
    configured time; the advisory lock and the stored date keep several workers from sending twice."""
    from app.services import notify

    at = _push_time(session)
    if at is None or not notify.enabled(session):
        return False
    local = (now or datetime.now(UTC)).astimezone(_zone(session))
    if (local.hour, local.minute) < at:
        return False
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(7, 2)")):
        return False
    row = session.get(AppSetting, LAST_SENT_KEY)
    today = local.date().isoformat()
    if row is not None and row.value == today:
        return False
    from app.services import runtime_settings

    hours = 168 if local.weekday() == 0 and runtime_settings.get(session, "digest_weekly_monday") else 24
    if not notify.send(push_message(digest(session, hours, now))):
        return False   # try again on the next check
    if row is None:
        session.add(AppSetting(key=LAST_SENT_KEY, value=today, updated_by="system"))
    else:
        row.value = today
    session.flush()
    return True
