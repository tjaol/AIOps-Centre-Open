"""The incubator as a portfolio (每日点子孵化 · 阶段 5, ADR-190).

* 总额度上限: all incubated projects together may use at most ``incubator_quota_share`` % (default 30) of the
  platform's 24-hour quota. The platform's quota is the providers' daily token limits (设置 → 用量上限), else the
  accounts' own daily limits (Agent 中心). ``incubator_daily_token_cap`` > 0 sets the cap in tokens instead. With
  neither, ``FALLBACK_CAP`` holds, so the incubator is never unlimited by accident. Over the cap, an incubated
  project starts no new real run; the task waits ("usage_limit: incubator total …") and carries on by itself
  once older usage drops out of the 24-hour window (waiting.resume_waiting). The main platform's own tasks are
  never held by it: the incubator gives way, not the platform.
* 成本看板: tokens, cost and score of every incubated project, and what a point of score cost.
* 月度回顾: one Markdown report per month (stage moves, scores, tokens, what to do next), pushed on the 1st.
* 归档与复活: archiving keeps everything (read only, no new tasks); reviving moves it back with a clean loop.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, Project, Task, UsageRecord
from app.services import incubator, limits, runtime_settings
from app.services.audit import audit
from app.services.errors import Conflict, Invalid, NotFound

log = logging.getLogger(__name__)

FALLBACK_CAP = 3_000_000          # tokens / 24 h when the platform has no quota to take a share of
WINDOW = timedelta(hours=24)
TOTAL_PREFIX = "usage_limit: incubator total"
MONTHLY_SENT_KEY = "incubator_monthly_sent"   # internal app_settings row: the last month pushed ("2026-11")


def _tokens_expr() -> Any:
    return func.coalesce(UsageRecord.input_tokens, 0) + func.coalesce(UsageRecord.output_tokens, 0)


def incubated_ids(session: Session) -> list[int]:
    return [p.id for p in session.scalars(select(Project).order_by(Project.id)) if incubator.record(p)]


# --------------------------------------------------------------------------- 总额度上限


def platform_quota(session: Session) -> tuple[int, str]:
    """(tokens per 24 h the platform may use, where that number comes from). 0 = the platform has no quota."""
    total = 0
    sources: list[str] = []
    for provider in ("claude_code", "codex"):
        lim = limits.token_limit(provider, session)
        if lim:
            total += lim
            sources.append("provider")
            continue
        own = 0
        for agent in session.scalars(select(AgentInstance).where(AgentInstance.provider_id == provider,
                                                                 AgentInstance.enabled.is_(True),
                                                                 AgentInstance.adapter != "mock")):
            own += limits.agent_token_limit(agent.config_json or {})
        if own:
            total += own
            sources.append("accounts")
    return total, ("+".join(sorted(set(sources))) if sources else "none")


def used_24h(session: Session, now: datetime | None = None) -> int:
    ids = incubated_ids(session)
    if not ids:
        return 0
    from app.services.usage_meter import TASK_RUNS

    since = (now or datetime.now(UTC)) - WINDOW
    return int(session.scalar(select(func.coalesce(func.sum(_tokens_expr()), 0)).where(
        TASK_RUNS, UsageRecord.project_id.in_(ids), UsageRecord.created_at >= since,
        UsageRecord.source_accuracy != "simulated")) or 0)


def quota(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """The incubator's total cap and how much of it the last 24 hours used (shown on the 孵化 page)."""
    share = int(runtime_settings.get(session, "incubator_quota_share"))
    fixed = int(runtime_settings.get(session, "incubator_daily_token_cap"))
    platform, source = platform_quota(session)
    if fixed:
        cap, how = fixed, "fixed"
    elif not share:
        cap, how = 0, "off"
    elif platform:
        cap, how = platform * share // 100, "share"
    else:
        cap, how = FALLBACK_CAP, "fallback"
    used = used_24h(session, now)
    return {"used_24h": used, "cap": cap, "share": share, "platform_quota": platform, "platform_source": source,
            "how": how, "over": bool(cap and used >= cap)}


def over_total(session: Session, project_id: int) -> str:
    """Why an incubated project may start no further real run (the incubator's total cap), else empty.
    Projects outside the incubator (the platform's own work) are never held by it."""
    project = session.get(Project, project_id)
    if project is None or not incubator.record(project):
        return ""
    q = quota(session)
    if not q["over"]:
        return ""
    return (f"{TOTAL_PREFIX} used {q['used_24h']:,} tokens in the last 24h (cap {q['cap']:,}, "
            f"{q['share']}% of the platform's quota); continues by itself when usage drops")


# --------------------------------------------------------------------------- 成本看板


def cost_board(session: Session, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    month_ago = now - timedelta(days=30)
    rows: list[dict[str, Any]] = []
    for project in session.scalars(select(Project).order_by(Project.id)):
        data = incubator.record(project)
        if not data:
            continue
        q = (select(func.coalesce(func.sum(_tokens_expr()), 0),
                    func.coalesce(func.sum(_tokens_expr()).filter(UsageRecord.created_at >= month_ago), 0),
                    func.coalesce(func.sum(UsageRecord.estimated_cost), 0))
             .where(UsageRecord.project_id == project.id, UsageRecord.source_accuracy != "simulated"))
        since = incubator._parse(data.get("enrolled_at"))
        if since is not None:
            q = q.where(UsageRecord.created_at >= since)
        total, last30, cost = session.execute(q).one()
        scores = [int(e["score"]) for e in data.get("evaluations", []) if isinstance(e, dict) and "score" in e]
        latest = scores[-1] if scores else None
        budget = incubator.token_budget(session, data)
        rows.append({"project_id": project.id, "name": project.name, "stage": data["stage"],
                     "tokens": int(total or 0), "tokens_30d": int(last30 or 0), "cost_usd": round(float(cost or 0), 2),
                     "token_budget": budget, "latest_score": latest,
                     "rounds": int((data.get("loop") or {}).get("round", 0)),
                     # 每分成本: tokens spent per point of the latest score (lower is better)
                     "tokens_per_point": int(int(total or 0) / latest) if latest else None})
    rows.sort(key=lambda r: -r["tokens"])
    return {"projects": rows, "quota": quota(session, now),
            "total_tokens": sum(r["tokens"] for r in rows), "total_tokens_30d": sum(r["tokens_30d"] for r in rows),
            "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 2)}


# --------------------------------------------------------------------------- 月度回顾


def _zone(session: Session) -> Any:
    from app.services.digest import _zone as digest_zone

    return digest_zone(session)


def month_range(session: Session, month: str) -> tuple[datetime, datetime]:
    try:
        first = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    except ValueError as exc:
        raise Invalid("month must look like 2026-12", code="invalid_month") from exc
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    zone = _zone(session)
    start = datetime(first.year, first.month, 1, tzinfo=zone).astimezone(UTC)
    end = datetime(nxt.year, nxt.month, 1, tzinfo=zone).astimezone(UTC)
    return start, end


def _in(at: Any, start: datetime, end: datetime) -> bool:
    dt = incubator._parse(at)
    return dt is not None and start <= dt < end


ZH_STAGE = {"founded": "立项", "building": "研发", "trial": "试用", "evaluating": "评估", "iterating": "迭代",
            "frozen": "冻结", "archived": "归档", "graduating": "毕业候选", "graduated": "已毕业"}


def monthly(session: Session, month: str) -> dict[str, Any]:
    """The month's review of every incubated project, from the platform's own records (no model, no cost)."""
    start, end = month_range(session, month)
    items: list[dict[str, Any]] = []
    for project in session.scalars(select(Project).order_by(Project.id)):
        data = incubator.record(project)
        if not data:
            continue
        enrolled = incubator._parse(data.get("enrolled_at"))
        if enrolled is not None and enrolled >= end:
            continue
        moves = [h for h in data.get("history", []) if isinstance(h, dict) and _in(h.get("at"), start, end)]
        evals = [e for e in data.get("evaluations", []) if isinstance(e, dict) and _in(e.get("at"), start, end)]
        tokens, cost = session.execute(select(func.coalesce(func.sum(_tokens_expr()), 0),
                                              func.coalesce(func.sum(UsageRecord.estimated_cost), 0))
                                       .where(UsageRecord.project_id == project.id,
                                              UsageRecord.source_accuracy != "simulated",
                                              UsageRecord.created_at >= start, UsageRecord.created_at < end)).one()
        done = int(session.scalar(select(func.count()).select_from(Task).where(
            Task.project_id == project.id, Task.state == "completed", Task.updated_at >= start,
            Task.updated_at < end)) or 0)
        items.append({"project_id": project.id, "name": project.name, "stage": data["stage"],
                      "moves": [{"to": h.get("to"), "at": h.get("at"), "reason": h.get("reason", "")} for h in moves],
                      "scores": [int(e["score"]) for e in evals], "tokens": int(tokens or 0),
                      "cost_usd": round(float(cost or 0), 2), "tasks_done": done,
                      "next": _next_step(session, project, data)})
    totals = {"tokens": sum(i["tokens"] for i in items), "cost_usd": round(sum(i["cost_usd"] for i in items), 2),
              "projects": len(items),
              "graduated": [i["name"] for i in items if any(m["to"] == "graduated" for m in i["moves"])],
              "archived": [i["name"] for i in items if any(m["to"] == "archived" for m in i["moves"])],
              "revived": [i["name"] for i in items
                          if any("复活" in str(m.get("reason", "")) for m in i["moves"])]}
    out = {"month": month, "projects": items, "totals": totals}
    out["markdown"] = _markdown(out)
    return out


def _next_step(session: Session, project: Project, data: dict[str, Any]) -> str:
    stage = data["stage"]
    if stage == "graduating":
        from app.services import graduation

        g = graduation.status(session, project, data)
        return "等你确认并入主平台" if g["ready"] else f"毕业候选，还差：{'；'.join(g['missing'])}"
    if stage == "frozen":
        days = int(runtime_settings.get(session, "incubator_freeze_days"))
        return f"已冻结：不复活的话 {days} 天后自动归档"
    if stage == "archived":
        return "已归档：数据全部保留，需要时在孵化页点“复活”"
    if stage == "graduated":
        return "已毕业"
    if incubator.over_budget(session, project.id):
        return "预算用完：提高预算或冻结"
    sug = incubator.suggestion(session, data)
    if sug and sug != stage:
        return f"建议：{ZH_STAGE.get(sug, sug)}"
    return f"继续{ZH_STAGE.get(stage, stage)}"


def _markdown(report: dict[str, Any]) -> str:
    t = report["totals"]
    lines = [f"# 孵化月报 · {report['month']}", "",
             f"- 在孵项目 {t['projects']} 个，本月用了 {t['tokens']:,} Token（约 ${t['cost_usd']:.2f}）。"]
    if t["graduated"]:
        lines.append(f"- 毕业：{'、'.join(t['graduated'])}")
    if t["archived"]:
        lines.append(f"- 归档：{'、'.join(t['archived'])}")
    if t["revived"]:
        lines.append(f"- 复活：{'、'.join(t['revived'])}")
    lines += ["", "| 项目 | 阶段 | 本月评分 | 本月 Token | 完成任务 | 下一步 |", "|---|---|---|---|---|---|"]
    for i in report["projects"]:
        scores = " → ".join(str(s) for s in i["scores"]) or "—"
        lines.append(f"| {i['name']} | {ZH_STAGE.get(i['stage'], i['stage'])} | {scores} | {i['tokens']:,} | "
                     f"{i['tasks_done']} | {i['next']} |")
    for i in report["projects"]:
        if i["moves"]:
            lines += ["", f"## {i['name']}"]
            for m in i["moves"]:
                lines.append(f"- {str(m['at'])[:10]} → {ZH_STAGE.get(str(m['to']), m['to'])}"
                             + (f"：{m['reason']}" if m.get("reason") else ""))
    if not report["projects"]:
        lines += ["", "这个月没有在孵项目。"]
    return "\n".join(lines) + "\n"


def previous_month(local: date) -> str:
    last = local.replace(day=1) - timedelta(days=1)
    return f"{last.year:04d}-{last.month:02d}"


def monthly_tick(session: Session, now: datetime | None = None) -> str:
    """On the 1st (local time, after 09:00), push last month's review once. Returns the month pushed, or ""."""
    local = (now or datetime.now(UTC)).astimezone(_zone(session))
    if local.day != 1 or local.hour < 9 or not incubated_ids(session):
        return ""
    month = previous_month(local.date())
    row = runtime_settings.locked_row(session, MONTHLY_SENT_KEY, "", "platform")
    if row.value == month:
        return ""
    row.value = month
    report = monthly(session, month)
    _push(session, f"孵化月报 · {month}",
          f"在孵 {report['totals']['projects']} 个，用了 {report['totals']['tokens']:,} Token。"
          "点开看每个项目的下一步。",
          f"/incubator?tab=monthly&month={month}")
    return month


def _push(session: Session, title: str, body: str, path: str) -> None:
    from app.config import get_settings
    from app.services import notify

    if not notify.enabled(session):
        return
    base = get_settings().notify_base_url.rstrip("/")
    url = f"{base}{path}"
    text = f"{title}\n{body}\n{url}"
    msg = {"title": title, "body": body, "url": url, "event": "incubator.notice", "group": "AI Ops Centre",
           "text": text, "content": text}
    session.info.setdefault("aiops_notify", []).append(msg)


# --------------------------------------------------------------------------- 归档与复活


def archive(session: Session, project_id: int, *, reason: str = "", actor: str) -> Project:
    """Stop spending on it; nothing is deleted. Open tasks of the project stay as they are (no new ones start)."""
    project = incubator.move(session, project_id, "archived", reason=reason or "归档", force=True, actor=actor)
    return project


def revive(session: Session, project_id: int, *, to: str = "trial", reason: str = "",
           token_budget_value: int | None = None, actor: str) -> Project:
    """Bring a frozen or archived project back (a person only: it starts spending again). The loop starts clean;
    the history and evaluations are kept. A budget the project ran out of can be raised in the same step."""
    if not incubator._person(actor):
        raise Conflict("复活要你本人确认（之后会再花 Token）(only a person can revive a project)",
                       code="incubation_gate")
    if to not in ("building", "trial"):
        raise Invalid("revive to building or trial", code="invalid_stage")
    project = session.get(Project, project_id, with_for_update=True)
    if project is None:
        raise NotFound("project not found")
    data = incubator.record(project)
    if data is None:
        raise NotFound("这个项目不在孵化里 (not in the incubator)")
    if data["stage"] not in incubator.STOPPED:
        raise Conflict(f"只有冻结或归档的项目可以复活（现在是 {ZH_STAGE.get(data['stage'], data['stage'])}）",
                       code="incubation_gate")
    if token_budget_value is not None:
        incubator.update(session, project_id, token_budget_value=token_budget_value, actor=actor)
        data = incubator.record(project) or data
    loop = {k: v for k, v in (data.get("loop") or {}).items() if k == "round"}
    project.settings_json = {**(project.settings_json or {}), incubator.KEY: {**data, "loop": loop}}
    incubator.move(session, project_id, to, reason=f"复活：{reason}" if reason else "复活", actor=actor)
    audit(session, action="incubation.revive", target_type="project", target_id=project_id, actor_id=actor,
          after={"stage": to})
    return project
