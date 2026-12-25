"""Safe rebuild (ADR-206): wait for a quiet moment, then let the PC rebuild the platform.

The platform is in production on the owner's PC (the owner, Dec 13: "以后新的东西上线不要影响现有正在运行的业务"). A
rebuild restarts api, worker and web, which cuts off whatever is running: an agent run, a reply being written, an
agent working in a terminal on the 3090, a friend's booked time (the share page goes away for a minute).

scripts/safe-rebuild.ps1 (双击 安全重建.cmd) asks the platform to *drain*: no new work starts (no job, reply or
machine stage is claimed), the work already running goes on to its end, and every page shows a banner. It polls
`waiting()` until nothing is left, then backs up, builds, swaps, checks `selfcheck()` and rolls back when that
fails. Drain has an expiry the script keeps renewing, so a closed window or a crashed script never leaves the
platform paused: it ends by itself within DRAIN_MAX_MINUTES at most. The owner can end it on the banner.

Work that waits during a drain is not lost: queued jobs and pending replies simply start once the drain ends.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    AppSetting,
    Conversation,
    ConversationMessage,
    Job,
    Machine,
    MachineBooking,
    Task,
    TerminalSession,
)

log = logging.getLogger(__name__)

STATE_KEY = "rebuild_drain"
HISTORY_KEY = "safe_rebuild_state"
DRAIN_MAX_MINUTES = 240        # one request can hold the platform at most this long (the script renews it)
DEFAULT_MINUTES = 15
HISTORY = 20

JOB_WORDS = {"develop": "开发", "review": "评审", "deliver": "交付", "plan": "规划", "reflect": "写复盘",
             "delegate": "分派", "assist": "协助", "ci": "修 CI 环境", "machine": "准备机器或写运行报告",
             "align": "画开工前的草图"}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


# --------------------------------------------------------------------------- the drain switch


def state(session: Session) -> dict[str, Any]:
    row = session.get(AppSetting, STATE_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def active(session: Session, now: datetime | None = None) -> bool:
    """True while a drain is on and has not expired. Read on every claim, so it must stay one cheap row read."""
    st = state(session)
    if not st.get("on"):
        return False
    try:
        return datetime.fromisoformat(str(st.get("until"))) > (now or _now())
    except ValueError:
        return False


def _save(session: Session, key: str, value: dict[str, Any], by: str) -> None:
    from app.services.runtime_settings import locked_row

    row = locked_row(session, key, {}, by)
    row.value = value
    row.updated_by = by
    session.flush()


def start(session: Session, *, minutes: int = DEFAULT_MINUTES, reason: str = "", by: str = "safe-rebuild",
          now: datetime | None = None) -> dict[str, Any]:
    """Turn the drain on, or renew it. `since` stays the first start, so the banner says how long it has waited."""
    now = now or _now()
    minutes = max(1, min(int(minutes), DRAIN_MAX_MINUTES))
    st = state(session)
    keep = bool(st.get("on")) and active(session, now)
    value = {"on": True, "since": st.get("since") if keep else _iso(now),
             "until": _iso(now + timedelta(minutes=minutes)),
             "reason": (reason or st.get("reason") or "安全重建：等正在跑的做完再重建")[:200], "by": by[:40],
             "stage": st.get("stage") if keep else "waiting"}
    _save(session, STATE_KEY, value, by)
    return value


def set_stage(session: Session, stage: str, minutes: int = DEFAULT_MINUTES) -> dict[str, Any]:
    """waiting → backup → building → switching → checking → rollback: shown on the banner."""
    value = start(session, minutes=minutes)
    value["stage"] = stage[:20]
    _save(session, STATE_KEY, value, value.get("by") or "safe-rebuild")
    return value


def stop(session: Session, by: str = "safe-rebuild") -> dict[str, Any]:
    st = state(session)
    if st.get("on"):
        st.update(on=False, ended_at=_iso(_now()), ended_by=by[:40])
        _save(session, STATE_KEY, st, by)
    return st


# --------------------------------------------------------------------------- what a rebuild would cut off


def _title(text: str, n: int = 40) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def waiting(session: Session, now: datetime | None = None, live_viewers: dict[int, int] | None = None
            ) -> list[dict[str, Any]]:
    """Everything a rebuild now would interrupt, in words the owner understands. Empty = quiet.

    `live_viewers` (terminal id → open pages) comes from the api process's terminal hub; the worker has none."""
    from app.services import bookings

    now = now or _now()
    out: list[dict[str, Any]] = []

    # 1. Agent jobs (develop, review, deliver …): the worker would be killed in the middle.
    for job, task in session.execute(
            select(Job, Task).join(Task, Task.id == Job.task_id).where(Job.status == "running").order_by(Job.id)):
        what = JOB_WORDS.get(job.kind.split("_")[0], job.kind)
        out.append({"kind": "job", "id": job.id, "task_id": task.id,
                    "text": f"任务 #{task.id}「{_title(task.title)}」正在{what}"})

    # 2. Replies being written: answers to the owner, brainstorm turns, terminal agent steps.
    rows = session.execute(
        select(ConversationMessage, Conversation)
        .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
        .where(ConversationMessage.status.in_(("running", "machine")))
        .order_by(ConversationMessage.id))
    for msg, conv in rows:
        if conv.kind == "terminal":
            continue   # counted with its terminal below
        if conv.kind == "brainstorm":
            doing = "Agent 在算力机器上查看" if msg.status == "machine" else "正在发言"
            text = f"头脑风暴「{_title(conv.title)}」{doing}"
        else:
            text = f"正在回答「{_title(conv.title)}」"
        out.append({"kind": "reply", "id": msg.id, "conversation_id": conv.id, "text": text})

    # 2b. ADR-209: a video being read (downloading, transcribing, summarizing)
    from app.services import videos

    out.extend(videos.busy(session))

    # 3. Terminals: an agent working (task machine stages, brainstorm look-ups, 让 Agent 做), or a page open on it.
    viewers = live_viewers or {}
    for row in session.scalars(select(TerminalSession).where(TerminalSession.status == "open")
                               .order_by(TerminalSession.id)):
        agent_state = (row.agent or {}).get("state")
        if agent_state in ("running", "paused"):
            goal = _title(str((row.agent or {}).get("goal") or ""), 30)
            how = "暂停中（等你确认或你接管了）" if agent_state == "paused" else "在做"
            out.append({"kind": "terminal", "id": row.id,
                        "text": f"终端「{row.machine_name}」里 Agent {how}{('：' + goal) if goal else ''}"})
        elif viewers.get(row.id):
            out.append({"kind": "terminal", "id": row.id, "text": f"终端「{row.machine_name}」有人开着在用"})

    # 4. Someone's booked time on a machine: the share page and the GPU watch stop for a minute.
    for b, name in session.execute(
            select(MachineBooking, Machine.name).join(Machine, Machine.id == MachineBooking.machine_id).where(
                MachineBooking.cancelled_at.is_(None), MachineBooking.start_at <= now, MachineBooking.end_at > now)):
        out.append({"kind": "booking", "id": b.id,
                    "text": f"「{name}」现在是 {b.who or '别人'} 的预约时间（到 {bookings.hhmm(b.end_at)}）",
                    "until": _iso(b.end_at)})
    return out


def view(session: Session, live_viewers: dict[int, int] | None = None) -> dict[str, Any]:
    """For the banner and the settings page."""
    st = state(session)
    on = active(session)
    items = waiting(session, live_viewers=live_viewers) if on else []
    queued = (session.scalar(select(func.count()).select_from(Job).where(Job.status == "queued")) or 0) if on else 0
    hist = session.get(AppSetting, HISTORY_KEY)
    return {"active": on, "since": st.get("since") if on else None, "until": st.get("until") if on else None,
            "stage": st.get("stage") if on else None, "reason": st.get("reason") if on else None,
            "waiting": items, "queued_jobs": queued,
            "history": list((hist.value or {}).get("history") or [])[:5] if hist is not None else []}


# --------------------------------------------------------------------------- gates used by the claimers


def terminal_conversations():  # noqa: ANN201 - a select
    """Conversations of open terminals whose agent is working: their steps go on during a drain (work in flight)."""
    return (select(TerminalSession.conversation_id)
            .where(TerminalSession.status == "open", TerminalSession.conversation_id.is_not(None),
                   TerminalSession.agent["state"].astext.in_(("running", "paused"))))


# --------------------------------------------------------------------------- after the swap


def selfcheck(session: Session, since: datetime | None = None) -> dict[str, Any]:
    """The new version's own check, asked by the script right after the swap."""
    from app.services import selfcheck as sc

    checks: list[dict[str, Any]] = []
    try:
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory

        root = Path(__file__).resolve().parents[2]
        heads = set(ScriptDirectory(str(root / "migrations")).get_heads())
        current = set(MigrationContext.configure(session.connection()).get_current_heads())
        ok = bool(heads) and current == heads
        checks.append({"key": "migrations", "ok": ok,
                       "text": f"数据库版本 {','.join(sorted(current)) or '无'}，代码要求 {','.join(sorted(heads))}"})
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        checks.append({"key": "migrations", "ok": False, "text": f"查不了数据库版本：{type(exc).__name__}: {exc}"})

    n = 0
    for row in session.scalars(select(AppSetting).where(AppSetting.key.startswith(sc.WORKER_KEY))):
        try:
            seen = datetime.fromisoformat(str(row.value))
        except ValueError:
            continue
        if seen > (since or _now() - sc.WORKER_FRESH):
            n += 1
    checks.append({"key": "worker", "ok": n > 0, "text": f"{n} 个 worker 在运行" if n else "还没有 worker 报到"})

    try:
        from app.main import app as the_app

        paths = set((the_app.openapi().get("paths") or {}).keys())
        need = ["/api/v1/tasks", "/api/v1/dashboard", "/api/v1/conversations", "/api/v1/machines"]
        missing = [p for p in need if p not in paths]
        checks.append({"key": "routes", "ok": not missing,
                       "text": "主要接口都在" if not missing else f"缺少接口：{', '.join(missing)}"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "routes", "ok": False, "text": f"{type(exc).__name__}: {exc}"})

    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def report(session: Session, *, ok: bool, stage: str, message: str, rolled_back: bool, db_restored: bool,
           waited_s: float, downtime_s: float, duration_s: float, log_tail: str) -> dict[str, Any]:
    now = _now()
    entry = {"at": _iso(now), "ok": ok, "stage": stage[:40], "message": message[:500], "rolled_back": rolled_back,
             "db_restored": db_restored, "waited_s": round(waited_s, 1), "downtime_s": round(downtime_s, 1),
             "duration_s": round(duration_s, 1), "log": log_tail[-4000:]}
    row = session.get(AppSetting, HISTORY_KEY)
    hist = list((row.value or {}).get("history") or []) if row is not None else []
    _save(session, HISTORY_KEY, {"history": [entry, *hist][:HISTORY]}, "safe-rebuild")
    _push(entry)
    return entry


def _push(entry: dict[str, Any]) -> None:
    from app.config import get_settings
    from app.services import notify

    if entry["stage"] == "waiting":
        return   # nothing happened: the script already told the owner on screen
    url = f"{get_settings().notify_base_url.rstrip('/')}/settings"
    if entry["ok"]:
        head = "安全重建完成"
        body = f"停机约 {int(entry['downtime_s'])} 秒，自查通过"
    else:
        head = "安全重建失败"
        back = ("已退回上一版" + ("（数据库也恢复了）" if entry["db_restored"] else "")) if entry["rolled_back"] \
            else "没能自动退回，请看设置页"
        body = f"{entry['message']}\n{back}"
    msg = {"title": head, "body": body, "url": url, "event": "platform.rebuild", "text": f"{head}\n{body}\n{url}",
           "content": f"{head}\n{body}\n{url}", "group": "AI Ops Centre"}
    try:
        notify.send(msg)
    except Exception:  # noqa: BLE001 - a push problem must not fail the report
        log.warning("rebuild push failed")
