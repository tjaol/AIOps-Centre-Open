"""ADR-220: each Claude account's real plan quota, and work handed out by it (智能分配).

Claude subscriptions (Pro, Max, Ultra) have a 5-hour window and 7-day windows. Before this, the platform only
learnt that an account was out when a run failed on its limit, and then left it alone for a fixed 5 hours.
Now it keeps, per agent (`agent_instances.quota_json`), the latest reading of every window:

  {"five_hour": {"used_pct": 62.0, "resets_at": iso, "status": "allowed", "source": "run" | "probe", "at": iso},
   "seven_day": {...}, "ceiling_5h": 1234567, "probe": {"at": iso, "error": ""}}

Where the readings come from, newest wins:
  - every Claude run: Claude Code sends a `rate_limit_event` (status, reset time, and how much is used when the
    server says) whenever the account's limit state changes; the adapter passes it on as a `rate_limit` event;
  - a probe every 15 minutes per account: `claude -p /usage` (a local command of the CLI: no prompt goes to the
    model), whose structured report lists the plan's usage rows. A login whose token cannot read its usage
    (e.g. a `claude setup-token` token without the user:profile scope) reports nothing; the probe then waits
    6 hours before it asks again and the page says so;
  - when neither has a number: an estimate, the tokens the platform saw in the last 5 hours against the account's
    learnt 5-hour ceiling (tokens used when it was at a known percentage, or when it hit its limit).

How it is used (setting `quota_dispatch`, on by default; `quota_reserve_pct`, default 10):
  - new work prefers the account with more left (in steps of 25 %, so small differences do not flip it);
  - an account with less than the reserve left takes no heavy work (development, planning, testing, fixing)
    while someone else can; under 3 % it takes no light work either (review, challenge, answers, brainstorm);
  - heavy work also skips an account whose 5-hour remainder (in tokens) is below what this kind of task usually
    takes;
  - an account that hit its limit is usable again as soon as its window has reset, not after a fixed 5 hours,
    and a task waiting on that limit is retried right after the reset time.
Mock agents and agents of other providers have no reading: they count as "unknown" (the middle step).

ADR-235: a real Codex account is read too (`account/rateLimits/read` of its app-server, by the same probe), but only
to show it: `readable` says whose quota is read and shown, `applies` whose quota decides who gets work.
"""

from __future__ import annotations

import logging
import statistics
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, AgentRun, Task, UsageRecord

log = logging.getLogger(__name__)

PROVIDER = "claude_code"
READABLE = (PROVIDER, "codex")   # ADR-235: read and shown; only PROVIDER counts when handing out work
FIVE_HOUR = "five_hour"
WINDOW_LEN = {FIVE_HOUR: timedelta(hours=5)}
SLACK = timedelta(minutes=10)   # clocks differ
HEAVY_ROLES = frozenset({"developer", "planner", "tester", "fixer"})
LIGHT_FLOOR = 3            # % left below which an account takes no work at all while someone else can
PROBE_EVERY = timedelta(minutes=15)
PROBE_RETRY_UNSUPPORTED = timedelta(hours=6)
PROBE_TIMEOUT = 45.0
UNKNOWN_BUCKET = 2         # an agent without a reading ranks like one with 50-74 % left
MIN_SAMPLES = 3            # task-size estimate needs this many earlier runs of the kind
NOT_REPORTED = {
    PROVIDER: "this login does not report its plan usage (a token from `claude setup-token` may lack the "
              "user:profile scope); readings from runs are used instead",
    "codex": "this Codex login does not report plan usage: only a ChatGPT login has plan windows, an API key is "
             "billed by use",
}
LABEL = {FIVE_HOUR: "5-hour", "seven_day": "7-day", "seven_day_opus": "7-day Opus",
         "seven_day_sonnet": "7-day Sonnet"}


def _now() -> datetime:
    return datetime.now(UTC)


def ts(value: Any) -> datetime | None:
    """Unix seconds (int / float / digits) or an ISO time -> aware datetime; None when it is neither."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, int | float) or (isinstance(value, str) and value.strip().replace(".", "", 1).isdigit()):
            return datetime.fromtimestamp(float(value), UTC)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def window_name(kind: Any) -> str:
    """The CLI's names for a window (rate_limit_event's rateLimitType, /usage's row kind) -> ours."""
    k = str(kind or "").strip().lower()
    if k in ("", "five_hour", "session", "5h"):
        return FIVE_HOUR
    if k in ("seven_day", "weekly", "weekly_all", "7d"):
        return "seven_day"
    if k.startswith("seven_day_") or k.startswith("weekly_"):
        rest = k.split("_", 2)[-1]
        return f"seven_day_{rest}" if rest and rest not in ("all", "scoped") else "seven_day"
    return k[:40]


def applies(agent: AgentInstance | None) -> bool:
    """Work is handed out by plan quota among real Claude Code accounts only."""
    return agent is not None and agent.provider_id == PROVIDER and agent.adapter == PROVIDER


def readable(agent: AgentInstance | None) -> bool:
    """A real account whose plan windows the platform can read and show (ADR-235)."""
    return agent is not None and agent.provider_id in READABLE and agent.adapter == agent.provider_id


def enabled(session: Session) -> bool:
    from app.services import runtime_settings

    return bool(runtime_settings.get(session, "quota_dispatch"))


def reserve(session: Session) -> int:
    from app.services import runtime_settings

    return int(runtime_settings.get(session, "quota_reserve_pct"))


# --------------------------------------------------------------------------- recording


def _tokens_since(session: Session, agent_id: str, since: datetime) -> int:
    tokens = session.scalar(
        select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                      + func.coalesce(UsageRecord.output_tokens, 0)), 0))
        .outerjoin(AgentRun, AgentRun.id == UsageRecord.run_id)   # conversations have no run (ADR-252)
        .where(func.coalesce(AgentRun.agent_instance_id, UsageRecord.agent_instance_id) == agent_id,
               UsageRecord.created_at >= since,
               UsageRecord.source_accuracy != "simulated"))
    return int(tokens or 0)


def record(session: Session, agent: AgentInstance, window: str, *, used_pct: float | None,
           resets_at: datetime | None, status: str = "", source: str = "run", at: datetime | None = None) -> None:
    """Keep the newest reading of one window. A reading without a number keeps the earlier number of the same
    window (same reset time); "rejected" means used up."""
    at = at or _now()
    q = dict(agent.quota_json or {})
    old: dict[str, Any] = q[window] if isinstance(q.get(window), dict) else {}
    same_window = bool(old) and resets_at is not None and old.get("resets_at") == resets_at.isoformat()
    if status == "rejected":
        used_pct = 100.0
    elif used_pct is None and same_window and not (status == "allowed" and old.get("status") == "rejected"):
        used_pct = old.get("used_pct")
    if used_pct is None and status == "allowed_warning":
        used_pct = 80.0   # Claude Code warns from about 80 % on; better a rough number than none
    pct = None if used_pct is None else round(max(0.0, min(100.0, float(used_pct))), 1)
    q[window] = {"used_pct": pct, "resets_at": resets_at.isoformat() if resets_at else None,
                 "status": status or "", "source": source, "at": at.isoformat()}
    # Learn how many tokens this account's 5-hour window holds, for the estimate and the task-size check.
    if window == FIVE_HOUR and resets_at is not None and pct:
        used = _tokens_since(session, agent.id, resets_at - WINDOW_LEN[FIVE_HOUR])
        if pct >= 10 and used > 0:
            q["ceiling_5h"] = int(used * 100 / pct)
    elif window == FIVE_HOUR and resets_at is not None and status == "allowed" and q.get("ceiling_5h") and \
            _tokens_since(session, agent.id, resets_at - WINDOW_LEN[FIVE_HOUR]) >= int(q["ceiling_5h"]):
        q.pop("ceiling_5h")   # more was used than it is said to hold, and Claude goes on: it was learnt wrongly
    agent.quota_json = q


def record_event(session: Session, agent_id: str, event: dict[str, Any]) -> None:
    """A `rate_limit` event from a run (see adapters/claude.py). Never raises into the run."""
    try:
        agent = session.get(AgentInstance, agent_id)
        if agent is None:
            return
        util = event.get("utilization")
        pct = None
        if isinstance(util, int | float) and not isinstance(util, bool):
            pct = float(util) * 100 if float(util) <= 1.0 else float(util)
        status = str(event.get("status") or "")
        reset = ts(event.get("resets_at"))
        if not event.get("window") and reset is not None and reset > _now() + WINDOW_LEN[FIVE_HOUR] + SLACK:
            # Not the 5-hour window: a model that is paid with usage credits was refused, "until" the first of the next
            # month (ADR-262). It says nothing about the plan's quota; it was kept as "5 hours used up".
            return
        record(session, agent, window_name(event.get("window")), used_pct=pct, resets_at=reset, status=status,
               source="run")
        if status == "rejected" and event.get("window") in (None, "", FIVE_HOUR):
            used = _tokens_since(session, agent.id, _now() - WINDOW_LEN[FIVE_HOUR])
            if used > 0:
                agent.quota_json = {**agent.quota_json, "ceiling_5h": used}
    except Exception:  # noqa: BLE001 - a reading is a nicety; the run must carry on
        log.exception("recording a quota reading of %s failed", agent_id)


def record_report(session: Session, agent: AgentInstance, rows: list[dict[str, Any]]) -> int:
    """The rows of `/usage` (kind, percent, resets_at). Returns how many windows were stored."""
    n = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("percent"), int | float):
            continue
        record(session, agent, window_name(row.get("kind")), used_pct=float(row["percent"]),
               resets_at=ts(row.get("resets_at")), status=str(row.get("severity") or ""), source="probe")
        n += 1
    return n


# --------------------------------------------------------------------------- reading


def _live_windows(agent: AgentInstance, now: datetime) -> dict[str, dict[str, Any]]:
    """Stored windows that have not reset yet (a window past its reset time is full again)."""
    out: dict[str, dict[str, Any]] = {}
    for name, w in (agent.quota_json or {}).items():
        if not isinstance(w, dict) or "used_pct" not in w or name == "overage":
            continue
        reset = ts(w.get("resets_at"))
        if reset is not None and reset <= now:
            continue
        if reset is None and (ts(w.get("at")) or now) < now - WINDOW_LEN.get(name, timedelta(days=7)):
            continue   # no reset time and older than the window itself: tells nothing any more
        out[name] = w
    return out


def state(session: Session, agent: AgentInstance, now: datetime | None = None) -> dict[str, Any]:
    """{"left_pct": 0-100 or None, "window", "resets_at", "source": "real" | "estimate" | "", "windows", "probe"}.
    left_pct is the tightest window: an account with 70 % of its 5 hours but 5 % of its week has 5 % left."""
    now = now or _now()
    if not readable(agent):
        return {"left_pct": None, "window": "", "resets_at": None, "source": "", "windows": {}, "probe": {}}
    q = agent.quota_json or {}
    windows = {k: v for k, v in _live_windows(agent, now).items() if v.get("used_pct") is not None}
    source = "real" if windows else ""
    if FIVE_HOUR not in windows and q.get("ceiling_5h"):
        used = _tokens_since(session, agent.id, now - WINDOW_LEN[FIVE_HOUR])
        windows[FIVE_HOUR] = {"used_pct": round(min(100.0, 100.0 * used / max(1, int(q["ceiling_5h"]))), 1),
                              "resets_at": None, "status": "", "source": "estimate", "at": now.isoformat()}
        source = source or "estimate"
    if not windows:
        return {"left_pct": None, "window": "", "resets_at": None, "source": "", "windows": {},
                "probe": q.get("probe") or {}}
    name, w = min(windows.items(), key=lambda kv: (-float(kv[1]["used_pct"]), kv[0] != FIVE_HOUR))
    return {"left_pct": int(round(100 - float(w["used_pct"]))), "window": name, "resets_at": w.get("resets_at"),
            "source": "estimate" if w.get("source") == "estimate" else source, "windows": windows,
            "probe": q.get("probe") or {}, "ceiling_5h": q.get("ceiling_5h")}


def left(session: Session, agent: AgentInstance) -> int | None:
    """Percent left in the tightest window, or None (no reading, not a Claude account, or dispatch by quota off)."""
    if not applies(agent) or not enabled(session):
        return None
    cache = session.info.setdefault("quota_left", {})
    if agent.id not in cache:
        cache[agent.id] = state(session, agent)["left_pct"]
    return cache[agent.id]   # type: ignore[no-any-return]


def bucket(session: Session, agent: AgentInstance) -> int:
    """0 (under 25 % left) .. 3 (75 % or more); unknown = 2. Higher goes first."""
    pct = left(session, agent)
    return UNKNOWN_BUCKET if pct is None else min(3, pct // 25)


def expected_tokens(session: Session, task: Task | None) -> int | None:
    """What development of this kind of task usually takes (median tokens of the last real developer runs of
    tasks of the same kind), or None while there are too few."""
    if task is None:
        return None
    from app.services.learning import categorize

    kind = categorize(task)
    cache = session.info.setdefault("quota_task_size", {})
    if kind in cache:
        return cache[kind]   # type: ignore[no-any-return]
    tokens = func.sum(func.coalesce(UsageRecord.input_tokens, 0) + func.coalesce(UsageRecord.output_tokens, 0))
    rows = session.execute(
        select(AgentRun.task_id, tokens).join(UsageRecord, UsageRecord.run_id == AgentRun.id)
        .where(AgentRun.role == "developer", AgentRun.status == "succeeded", UsageRecord.source_accuracy != "simulated",
               AgentRun.task_id != task.id)
        .group_by(AgentRun.id, AgentRun.task_id).order_by(AgentRun.id.desc()).limit(60)).all()
    by_task = {t.id: t for t in session.scalars(select(Task).where(Task.id.in_({r[0] for r in rows})))} if rows else {}
    same = [int(n) for tid, n in rows if n and tid in by_task and categorize(by_task[tid]) == kind]
    cache[kind] = int(statistics.median(same)) if len(same) >= MIN_SAMPLES else None
    return cache[kind]   # type: ignore[no-any-return]


def _when(value: Any, session: Session) -> str:
    dt = ts(value)
    if dt is None:
        return ""
    from zoneinfo import ZoneInfo

    from app.services import runtime_settings

    tz = str(runtime_settings.get(session, "digest_timezone") or "UTC")
    try:
        local = dt.astimezone(ZoneInfo(tz))
    except Exception:  # noqa: BLE001
        local, tz = dt, "UTC"
    return f", resets {local:%m-%d %H:%M} {tz}"


def low(session: Session, agent: AgentInstance | None, role: str, task: Task | None = None) -> str:
    """Why this account should not take this kind of work now ("" = it may). Only says no on a real reading
    or an estimate; with dispatch by quota off it never says no."""
    if agent is None or not applies(agent) or not enabled(session):
        return ""
    st = state(session, agent)
    pct = st["left_pct"]
    if pct is None:
        return ""
    heavy = role in HEAVY_ROLES
    floor = reserve(session) if heavy else LIGHT_FLOOR
    label = LABEL.get(st["window"], st["window"])
    if pct < floor:
        return f"{agent.id} has only {pct}% of its {label} quota left{_when(st['resets_at'], session)}"
    if heavy and role == "developer" and st["window"] == FIVE_HOUR and st.get("ceiling_5h"):
        need = expected_tokens(session, task)
        have = int(st["ceiling_5h"]) * pct // 100
        if need and have < need:
            return (f"{agent.id} has about {have:,} tokens of its 5-hour quota left; this kind of task usually "
                    f"takes {need:,}{_when(st['resets_at'], session)}")
    return ""


def limit_over(session: Session, agent_id: str, since: datetime, now: datetime | None = None) -> bool:
    """The account hit its limit at `since`; is that over? Yes once a reading taken after it says it may work
    again, or once the window it hit has reset."""
    agent = session.get(AgentInstance, agent_id)
    if agent is None or not applies(agent):
        return False
    now = now or _now()
    hit = False
    for w in (agent.quota_json or {}).values():
        if not isinstance(w, dict) or "status" not in w:
            continue
        at, reset = ts(w.get("at")), ts(w.get("resets_at"))
        if at is None or at < since - timedelta(minutes=2):
            continue
        if w.get("status") == "rejected" or (w.get("used_pct") or 0) >= 100:
            if reset is None or reset > now:
                return False
            hit = True   # it reset since
        elif at > since and w.get("source") in ("run", "probe"):
            hit = True
    return hit


def reset_time(session: Session, agent_id: str, now: datetime | None = None) -> datetime | None:
    """When the account's used-up window resets, if a reading says so (for waiting exactly that long)."""
    agent = session.get(AgentInstance, agent_id)
    if agent is None or not applies(agent):
        return None
    now = now or _now()
    times = [ts(w.get("resets_at")) for w in (agent.quota_json or {}).values()
             if isinstance(w, dict) and (w.get("status") == "rejected" or (w.get("used_pct") or 0) >= 100)]
    future = [t for t in times if t is not None and t > now]
    return max(future) if future else None


def view(session: Session, agent: AgentInstance) -> dict[str, Any] | None:
    """For the pages: None when the agent has no plan windows."""
    if not readable(agent):
        return None
    st = state(session, agent)
    probe = st.get("probe") or {}
    return {"left_pct": st["left_pct"], "window": st["window"], "resets_at": st["resets_at"], "source": st["source"],
            "windows": {k: {"used_pct": v.get("used_pct"), "resets_at": v.get("resets_at"), "source": v.get("source")}
                        for k, v in st["windows"].items()},
            "probe_at": probe.get("at"), "probe_error": probe.get("error") or ""}


# --------------------------------------------------------------------------- probe


def probe_due(agent: AgentInstance, now: datetime | None = None) -> bool:
    """A real Claude or Codex account that is switched on, and was not probed in the last 15 minutes (6 hours after its
    login said it cannot report usage). A run's reading in the last 15 minutes is as good as a probe."""
    if not readable(agent) or not agent.enabled or agent.health == "unhealthy":
        return False
    now = now or _now()
    q = agent.quota_json or {}
    probe = q.get("probe") or {}
    last = ts(probe.get("at"))
    if last is not None and now - last < (PROBE_RETRY_UNSUPPORTED if probe.get("unsupported") else PROBE_EVERY):
        return False
    fresh = [ts(w.get("at")) for w in q.values() if isinstance(w, dict) and w.get("source") == "run"
             and w.get("used_pct") is not None]
    return not any(t is not None and now - t < PROBE_EVERY for t in fresh)


def probe_if_due(now: datetime | None = None) -> list[str]:
    """Worker tick (every minute): probe the accounts that are due, one worker at a time. Returns the probed ids."""
    from app.db import session_scope

    now = now or _now()
    with session_scope() as s:
        if not enabled(s):
            return []
        claimed = []
        rows = s.scalars(select(AgentInstance).where(AgentInstance.provider_id.in_(READABLE))
                         .order_by(AgentInstance.id).with_for_update(skip_locked=True))
        for a in rows:
            if probe_due(a, now):
                a.quota_json = {**(a.quota_json or {}), "probe": {**((a.quota_json or {}).get("probe") or {}),
                                                                  "at": now.isoformat()}}
                claimed.append(a.id)
    return [agent_id for agent_id in claimed if probe(agent_id, now)]


def probe(agent_id: str, now: datetime | None = None) -> bool:
    """Ask one account now and store what it says; the worker's tick and the page's refresh button (ADR-246) both
    come here. No transaction is open while the account answers. False when the agent is gone."""
    import asyncio

    from app.adapters.registry import get_adapter
    from app.db import session_scope

    now = now or _now()
    with session_scope() as s:
        agent = s.get(AgentInstance, agent_id)
        if agent is None:
            return False
        s.expunge(agent)
    error, unsupported, rows = "", False, []
    try:
        adapter = get_adapter(agent)
        rows = asyncio.run(asyncio.wait_for(adapter.read_usage(), PROBE_TIMEOUT))   # type: ignore[attr-defined]
        if not rows:
            error, unsupported = NOT_REPORTED[agent.provider_id], True
    except Exception as exc:  # noqa: BLE001 - shown on the page, never raised
        from app.services.redact import redact_text

        error = f"{type(exc).__name__}: {redact_text(str(exc))[:300]}"
    with session_scope() as s:
        agent = s.get(AgentInstance, agent_id)
        if agent is None:
            return False
        n = record_report(s, agent, rows) if rows else 0
        agent.quota_json = {**(agent.quota_json or {}),
                            "probe": {"at": now.isoformat(), "error": error, "unsupported": unsupported, "windows": n}}
    return True
