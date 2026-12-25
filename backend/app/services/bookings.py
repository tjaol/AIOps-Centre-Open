"""机器时刻表 (ADR-202): book time on one of the owner's machines in advance, share it with one other person.

The owner books on the 算力 page; someone else (who shares the machine) books through a share
link that reaches only that machine's timetable. Bookings of one machine never overlap. While someone else's
booking is on, an agent does not start working on the machine, and one already working stops before its next
command (the owner can shorten or cancel the booking, or take over by hand).

Live "is it busy" comes from three places, shown side by side: the timetable, the platform's own terminals
(an agent working), and the GPU itself (`nvidia-smi` over SSH, at most once a minute).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Machine, MachineBooking, MachineShare, TerminalSession
from app.services.errors import DomainError
from app.services.redact import redact_text

MIN_MINUTES = 15
MAX_DAYS = 7              # one booking at most a week (a long training run)
AHEAD_DAYS = 60           # how far ahead one can book
PAST_GRACE = timedelta(minutes=10)   # "from now" filled in a minute ago still counts
SHARE_OPEN_LIMIT = 40     # bookings one share link may hold that have not ended yet
GPU_TTL = 60.0            # seconds a GPU reading is reused
GPU_TIMEOUT = 20.0


def _now() -> datetime:
    return datetime.now(UTC)


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(get_settings().digest_timezone or "UTC")
    except Exception:  # noqa: BLE001 - a bad setting must not break booking
        return ZoneInfo("UTC")


def hhmm(at: datetime, *, day: bool = False) -> str:
    local = at.astimezone(_tz())
    return local.strftime("%m-%d %H:%M" if day else "%H:%M")


def span(b: MachineBooking) -> str:
    same_day = b.start_at.astimezone(_tz()).date() == b.end_at.astimezone(_tz()).date()
    return f"{hhmm(b.start_at, day=True)}–{hhmm(b.end_at, day=not same_day)}"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- read


def active(machine_id: int):  # noqa: ANN201 - a select
    return select(MachineBooking).where(MachineBooking.machine_id == machine_id,
                                         MachineBooking.cancelled_at.is_(None))


def between(db: Session, machine_id: int, start: datetime, end: datetime) -> list[MachineBooking]:
    q = active(machine_id).where(MachineBooking.end_at > start, MachineBooking.start_at < end)
    return list(db.scalars(q.order_by(MachineBooking.start_at)))


def current(db: Session, machine_id: int, now: datetime | None = None) -> MachineBooking | None:
    now = now or _now()
    q = active(machine_id).where(MachineBooking.start_at <= now, MachineBooking.end_at > now)
    return db.scalar(q.order_by(MachineBooking.start_at).limit(1))


def upcoming(db: Session, machine_id: int, now: datetime | None = None) -> MachineBooking | None:
    now = now or _now()
    q = active(machine_id).where(MachineBooking.start_at > now)
    return db.scalar(q.order_by(MachineBooking.start_at).limit(1))


def held_by_other(db: Session, machine_id: int | None, now: datetime | None = None) -> MachineBooking | None:
    """Someone else's booking that is on now (made through a share link), or None."""
    if not machine_id:
        return None
    b = current(db, machine_id, now)
    return b if b is not None and b.source == "share" else None


def held_message(machine_name: str, b: MachineBooking) -> str:
    what = f"，用来{b.purpose[:80]}" if b.purpose else ""
    return (f"{machine_name} 现在是 {b.who or '别人'} 的预约时间（{span(b)}{what}）。"
            "等预约结束再让 Agent 做；要提前用，先在时刻表上和对方商量，改短或取消那条预约")


def booking_out(b: MachineBooking, *, share_id: int | None = None, owner: bool = True,
                now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    mine = owner if share_id is None else (b.source == "share" and b.share_id == share_id)
    return {"id": b.id, "who": b.who, "purpose": b.purpose, "start_at": b.start_at, "end_at": b.end_at,
            "source": b.source, "mine": bool(mine), "can_cancel": bool(mine) and b.end_at > now,
            "on_now": b.start_at <= now < b.end_at}


def brief(b: MachineBooking | None) -> dict[str, Any] | None:
    if b is None:
        return None
    return {"id": b.id, "who": b.who, "purpose": b.purpose, "start_at": b.start_at, "end_at": b.end_at,
            "source": b.source}


# --------------------------------------------------------------------------- change


def create(db: Session, machine_id: int, *, who: str, purpose: str, start_at: datetime, end_at: datetime,
           source: str = "owner", share_id: int | None = None, now: datetime | None = None) -> MachineBooking:
    now = now or _now()
    start_at, end_at = _aware(start_at), _aware(end_at)
    who = " ".join((who or "").split())[:60]
    purpose = (purpose or "").strip()[:500]
    if not who:
        raise DomainError("写上是谁在用", status=422, code="no_who")
    if end_at <= start_at:
        raise DomainError("结束时间要晚于开始时间", status=422, code="bad_range")
    if end_at - start_at < timedelta(minutes=MIN_MINUTES):
        raise DomainError(f"最短预约 {MIN_MINUTES} 分钟", status=422, code="too_short")
    if end_at - start_at > timedelta(days=MAX_DAYS):
        raise DomainError(f"一条预约最长 {MAX_DAYS} 天：更长的分几条", status=422, code="too_long")
    if end_at <= now:
        raise DomainError("这段时间已经过去了", status=422, code="in_past")
    if start_at < now - PAST_GRACE:
        start_at = now   # "from earlier today" means from now: the past cannot be booked
    if start_at > now + timedelta(days=AHEAD_DAYS):
        raise DomainError(f"最多提前 {AHEAD_DAYS} 天预约", status=422, code="too_far")
    # one booking at a time per machine: lock the machine row, then look for an overlap
    machine = db.scalar(select(Machine).where(Machine.id == machine_id).with_for_update())
    if machine is None:
        raise DomainError("machine not found", status=404, code="not_found")
    if share_id is not None:
        held = db.scalar(select(func.count()).select_from(MachineBooking)
                         .where(MachineBooking.share_id == share_id, MachineBooking.cancelled_at.is_(None),
                                MachineBooking.end_at > now)) or 0
        if held >= SHARE_OPEN_LIMIT:
            raise DomainError(f"这个链接已经有 {held} 条没结束的预约，先取消一些", status=409, code="too_many")
    clash = between(db, machine_id, start_at, end_at)
    if clash:
        c = clash[0]
        what = f"（{c.purpose[:60]}）" if c.purpose else ""
        raise DomainError(f"和 {c.who} 的预约冲突：{span(c)}{what}。换个时间", status=409, code="overlap")
    b = MachineBooking(machine_id=machine_id, who=who, purpose=purpose, start_at=start_at, end_at=end_at,
                       source=source, share_id=share_id)
    db.add(b)
    db.flush()
    return b


def cancel(db: Session, machine_id: int, booking_id: int, *, share_id: int | None = None,
           now: datetime | None = None) -> MachineBooking:
    """The owner may cancel any booking; a share link only its own. One that is on now ends now instead."""
    now = now or _now()
    b = db.get(MachineBooking, booking_id)
    if b is None or b.machine_id != machine_id or b.cancelled_at is not None:
        raise DomainError("没有这条预约（可能已经取消了）", status=404, code="not_found")
    if share_id is not None and not (b.source == "share" and b.share_id == share_id):
        raise DomainError("只能取消自己的预约", status=403, code="not_yours")
    if b.end_at <= now:
        raise DomainError("这条预约已经结束了", status=409, code="ended")
    if b.start_at < now:
        b.end_at = now   # ends early; what happened stays on the timetable
    else:
        b.cancelled_at = now
    db.flush()
    return b


# --------------------------------------------------------------------------- share links


def new_share(db: Session, machine_id: int, label: str, machine_user: str = "") -> MachineShare:
    if db.get(Machine, machine_id) is None:
        raise DomainError("machine not found", status=404, code="not_found")
    share = MachineShare(machine_id=machine_id, label=" ".join((label or "").split())[:60],
                         machine_user=(machine_user or "").strip()[:64], token=secrets.token_urlsafe(24))
    db.add(share)
    db.flush()
    return share


def share_by_token(db: Session, token: str) -> MachineShare | None:
    if not token or len(token) < 20 or len(token) > 64:
        return None
    share = db.scalar(select(MachineShare).where(MachineShare.token == token))
    if share is None or share.revoked_at is not None:
        return None
    return share


def share_out(s: MachineShare) -> dict[str, Any]:
    return {"id": s.id, "machine_id": s.machine_id, "label": s.label, "machine_user": s.machine_user,
            "token": s.token, "created_at": s.created_at,
            "last_used_at": s.last_used_at, "revoked": s.revoked_at is not None}


# --------------------------------------------------------------------------- live status


_gpu: dict[int, tuple[float, dict[str, Any]]] = {}
_gpu_locks: dict[int, asyncio.Lock] = {}

GPU_COMMAND = (
    "nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu "
    "--format=csv,noheader,nounits || exit 3; echo '@@apps'; "
    "nvidia-smi --query-compute-apps=pid,used_memory,process_name --format=csv,noheader,nounits 2>/dev/null; "
    "echo '@@ps'; P=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | paste -sd, -); "
    '[ -n "$P" ] && ps -o pid=,user=,etime=,args= -p "$P" 2>/dev/null; true'
)


def _num(v: str) -> float | None:
    try:
        return float(v.strip())
    except ValueError:
        return None


def parse_gpu(out: str) -> dict[str, Any]:
    """`GPU_COMMAND` output -> {gpus: [...], processes: [...]}."""
    head, _, rest = out.partition("@@apps")
    apps_text, _, ps_text = rest.partition("@@ps")
    gpus = []
    for line in head.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 6:
            continue
        gpus.append({"index": p[0], "name": p[1], "util": _num(p[2]), "mem_used": _num(p[3]),
                     "mem_total": _num(p[4]), "temp": _num(p[5])})
    owners: dict[str, dict[str, str]] = {}
    for line in ps_text.strip().splitlines():
        p = line.split(None, 3)
        if len(p) >= 3:
            owners[p[0]] = {"user": p[1], "elapsed": p[2], "args": p[3] if len(p) > 3 else ""}
    procs = []
    for line in apps_text.strip().splitlines():
        p = [x.strip() for x in line.split(",", 2)]
        if len(p) < 3 or not p[0].isdigit():
            continue
        who = owners.get(p[0], {})
        name = p[2].replace("\\", "/").rsplit("/", 1)[-1]
        procs.append({"pid": int(p[0]), "mem": _num(p[1]), "name": name[:80], "user": who.get("user", ""),
                      "elapsed": who.get("elapsed", ""), "args": redact_text(who.get("args", ""))[:200]})
    return {"gpus": gpus, "processes": procs}


def gpu_busy(gpu: dict[str, Any] | None) -> bool | None:
    if not gpu or not gpu.get("ok"):
        return None
    util = max((g.get("util") or 0) for g in gpu.get("gpus") or [{}])
    return bool(gpu.get("processes")) or util >= 10


async def gpu_reading(machine: dict[str, Any], *, fresh: bool = False) -> dict[str, Any] | None:
    """The machine's GPU now (cached for a minute). None where it cannot be read this way (the small agent's
    machines, macOS, Windows): the timetable and the terminals still say who is on it."""
    if machine.get("connection") != "ssh" or machine.get("os") != "linux":
        return None
    mid = int(machine["id"])
    hit = _gpu.get(mid)
    if hit and not fresh and time.monotonic() - hit[0] < GPU_TTL:
        return hit[1]
    lock = _gpu_locks.setdefault(mid, asyncio.Lock())
    async with lock:
        hit = _gpu.get(mid)
        if hit and not fresh and time.monotonic() - hit[0] < GPU_TTL:
            return hit[1]
        reading = await _read_gpu(machine)
        _gpu[mid] = (time.monotonic(), reading)
        return reading


async def _read_gpu(machine: dict[str, Any]) -> dict[str, Any]:
    from app.services.terminal_hub import ssh_connect

    at = _now()
    try:
        conn, _addr = await ssh_connect(machine)
    except DomainError as exc:
        return {"ok": False, "at": at, "error": exc.message[:300], "gpus": [], "processes": []}
    try:
        result = await asyncio.wait_for(conn.run(GPU_COMMAND, check=False), GPU_TIMEOUT)
        out = str(result.stdout or "")
        code = result.exit_status
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "at": at, "error": f"读取 GPU 失败：{type(exc).__name__}", "gpus": [], "processes": []}
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    parsed = parse_gpu(out)
    if code == 3 or not parsed["gpus"]:
        return {"ok": False, "at": at, "error": "这台机器上没有 nvidia-smi（或读不到显卡）", "gpus": [],
                "processes": []}
    return {"ok": True, "at": at, "error": "", **parsed}


def forget_gpu(machine_id: int) -> None:
    _gpu.pop(machine_id, None)


def agent_working(db: Session, machine_id: int) -> bool:
    rows = db.scalars(select(TerminalSession).where(TerminalSession.machine_id == machine_id,
                                                    TerminalSession.status == "open"))
    return any(r.controller == "agent" and (r.agent or {}).get("state") == "running" for r in rows)


def status(db: Session, machine: Machine, gpu: dict[str, Any] | None, *, owner: bool = True,
           now: datetime | None = None) -> dict[str, Any]:
    """What a viewer needs to see at a glance: is anyone booked now, what is next, is the GPU busy.
    A share link sees GPU processes without their command lines."""
    now = now or _now()
    open_terms = db.scalar(select(func.count()).select_from(TerminalSession)
                           .where(TerminalSession.machine_id == machine.id, TerminalSession.status == "open")) or 0
    g = dict(gpu) if gpu else None
    if g and not owner:
        g["processes"] = [{k: v for k, v in p.items() if k != "args"} for p in g.get("processes") or []]
        g["error"] = "读不到显卡" if g.get("error") else ""
    now_b = current(db, machine.id, now)
    busy = gpu_busy(g)
    working = agent_working(db, machine.id)
    state = "booked" if now_b else "busy" if (busy or working) else "idle"
    found = warnings(db, machine, gpu, now=now)
    return {"state": state, "now": brief(now_b), "next": brief(upcoming(db, machine.id, now)), "gpu": g,
            "gpu_busy": busy, "agent_working": working, "open_terminals": int(open_terms), "at": now,
            "warnings": [{k: v for k, v in w.items() if k != "key"} for w in found]}


# --------------------------------------------------------------------------- watching the timetable is kept


OVERRUN_LOOKBACK = timedelta(hours=12)   # a booking that ended this long ago is still checked for leftovers
PUSH_AGAIN = 2 * 3600.0                  # the same warning is pushed again after two hours at most
MONITOR_SECONDS = 60.0
_pushed: dict[str, float] = {}


def _proc_text(procs: list[dict[str, Any]]) -> str:
    parts = [f"{p.get('user') or '?'} 的 {p.get('name') or '进程'}"
             + (f"（{int(p['mem'])} MB）" if p.get("mem") else "") for p in procs[:3]]
    more = f" 等 {len(procs)} 个" if len(procs) > 3 else ""
    return "、".join(parts) + more


def warnings(db: Session, machine: Machine, gpu: dict[str, Any] | None,
             now: datetime | None = None) -> list[dict[str, Any]]:
    """Is the machine used the way the timetable says? Each warning: {kind, level (warn / info), text, key}.

    Whose a GPU process is comes from its Linux user: the owner is the user the platform logs in as, someone
    with a share link is the login written on their link. Without a known login only what is certain is said."""
    now = now or _now()
    out: list[dict[str, Any]] = []
    cur = current(db, machine.id, now)
    shares = {x.id: x for x in db.scalars(select(MachineShare).where(MachineShare.machine_id == machine.id))}
    owner_user = machine.username or ""
    guest_users = {x.machine_user: x for x in shares.values() if x.machine_user}

    def user_of(b: MachineBooking) -> str:
        if b.source == "share":
            sh = shares.get(b.share_id or 0)
            return sh.machine_user if sh else ""
        return owner_user

    if cur is not None and cur.source == "share" and agent_working(db, machine.id):
        out.append({"kind": "agent_in_booking", "level": "warn", "key": f"{machine.id}:agent:{cur.id}",
                    "text": f"现在是 {cur.who} 的预约时间（{span(cur)}），平台的 Agent 还在这台机器上操作"})
    procs = list((gpu or {}).get("processes") or []) if gpu and gpu.get("ok") else []
    if not procs:
        return out
    if cur is not None:
        holder = user_of(cur)
        if holder:
            others = [p for p in procs if p.get("user") and p["user"] != holder]
        elif cur.source == "share":
            others = [p for p in procs if p.get("user") and p["user"] == owner_user]
        else:
            others = [p for p in procs if p.get("user") in guest_users]
        if others:
            users = sorted({p["user"] for p in others})
            out.append({"kind": "other_in_booking", "level": "warn",
                        "key": f"{machine.id}:other:{cur.id}:{','.join(users)}",
                        "text": f"现在是 {cur.who} 的预约时间（{span(cur)}），GPU 上还有别人的进程："
                                f"{_proc_text(others)}"})
        return out
    # nobody booked now: what is still running belongs to a booking that ended, or to nobody's
    last = db.scalar(active(machine.id).where(MachineBooking.end_at <= now,
                                              MachineBooking.end_at > now - OVERRUN_LOOKBACK)
                     .order_by(MachineBooking.end_at.desc()).limit(1))
    if last is not None:
        lu = user_of(last)
        left = [p for p in procs if lu and p.get("user") == lu]
        if left:
            nxt = upcoming(db, machine.id, now)
            soon = f"，下一条是 {nxt.who} {hhmm(nxt.start_at, day=True)} 开始" if nxt else ""
            out.append({"kind": "overrun", "level": "warn", "key": f"{machine.id}:overrun:{last.id}",
                        "text": f"{last.who} 的预约 {hhmm(last.end_at, day=True)} 已经结束，GPU 上还有 TA 的进程："
                                f"{_proc_text(left)}{soon}"})
            procs = [p for p in procs if p not in left]
    if procs:
        out.append({"kind": "unbooked", "level": "info",
                    "key": f"{machine.id}:unbooked:{','.join(sorted({str(p.get('user')) for p in procs}))}",
                    "text": f"现在没有人预约，但 GPU 在用：{_proc_text(procs)}。要用就在时刻表上补一条预约"})
    return out


def push_warnings(db: Session, machine: Machine, found: list[dict[str, Any]], now_s: float | None = None) -> int:
    """Phone push (when set up) for each new `warn`, once per two hours each. Returns how many were queued."""
    from app.config import get_settings
    from app.services import notify

    now_s = time.time() if now_s is None else now_s
    for k, at in list(_pushed.items()):
        if now_s - at > PUSH_AGAIN:
            _pushed.pop(k, None)
    fresh = [w for w in found if w["level"] == "warn" and w["key"] not in _pushed]
    if not fresh or not notify.enabled(db) or notify.in_quiet_hours(db):
        return 0
    url = f"{get_settings().notify_base_url.rstrip('/')}/machines/{machine.id}/schedule"
    head = f"{machine.name}：没按时刻表用"
    for w in fresh:
        _pushed[w["key"]] = now_s
        db.info.setdefault("aiops_notify", []).append(
            {"title": head, "body": w["text"], "url": url, "event": "machine.booking_warning",
             "text": f"{head}\n{w['text']}\n{url}", "content": f"{head}\n{w['text']}\n{url}",
             "group": "AI Ops Centre"})
    return len(fresh)


def _watched() -> list[dict[str, Any]]:
    """Machines whose GPU can be read and that have a timetable (a booking or a share link)."""
    from app.db import session_scope

    with session_scope() as s:
        has = (select(MachineBooking.machine_id).union(select(MachineShare.machine_id)))
        ids = set(s.scalars(has))
        return [{"id": m.id, "name": m.name, "os": m.os, "connection": m.connection,
                 "addresses": list(m.addresses or []), "port": m.port or 22, "username": m.username,
                 "host_key": m.host_key}
                for m in s.scalars(select(Machine).where(Machine.id.in_(ids or {0})))
                if m.connection == "ssh" and m.os == "linux"]


def _online(machine: Machine, gpu: dict[str, Any] | None) -> bool | None:
    """Reachable right now? The small agent: is it polling (the api's hub). SSH: only known when the GPU was
    just read (a reading, or "no nvidia-smi", means the login worked)."""
    if machine.connection == "agent":
        from app.services.terminal_hub import hub

        return hub.online(machine.id)
    if gpu is None:
        return None
    return bool(gpu.get("ok")) or "nvidia-smi" in str(gpu.get("error") or "")


def record_live(db: Session, machine: Machine, gpu: dict[str, Any] | None, found: list[dict[str, Any]],
                now: datetime | None = None) -> dict[str, Any]:
    """ADR-205: the api's last look at a machine, kept in machine.info["live"] so the answer area (another
    process) can say whether it is online, what is on its GPU and which timetable warnings stand.
    One atomic jsonb_set: the rest of info (the 机器档案 findings) is never rewritten here."""
    g = None
    if gpu is not None:
        at = gpu.get("at") or now or _now()
        g = {"ok": bool(gpu.get("ok")), "at": at.isoformat() if isinstance(at, datetime) else str(at),
             "error": str(gpu.get("error") or "")[:200], "gpus": list(gpu.get("gpus") or [])[:8],
             "processes": [{k: v for k, v in p.items() if k != "args"} for p in (gpu.get("processes") or [])[:12]]}
    live = {"at": (now or _now()).isoformat(), "online": _online(machine, gpu), "gpu": g,
            "warnings": [{"kind": w.get("kind"), "level": w.get("level"), "text": w.get("text")} for w in found]}
    db.execute(text("UPDATE machines SET info = jsonb_set(coalesce(info, '{}'::jsonb), '{live}', "
                    "CAST(:v AS jsonb), true) WHERE id = :id"), {"v": json.dumps(live, default=str), "id": machine.id})
    return live


async def monitor_once() -> int:
    """One look at every watched machine; returns how many warnings were pushed. Every machine's live state
    (online, GPU, warnings) is written down for the answer area (ADR-205)."""
    from app.db import session_scope

    pushed = 0
    watched = await asyncio.to_thread(_watched)
    for mdict in watched:
        gpu = await gpu_reading(mdict)

        def check(mdict: dict[str, Any] = mdict, gpu: dict[str, Any] | None = gpu) -> int:
            with session_scope() as s:
                m = s.get(Machine, mdict["id"])
                if m is None:
                    return 0
                found = warnings(s, m, gpu)
                record_live(s, m, gpu, found)
                return push_warnings(s, m, found)

        pushed += await asyncio.to_thread(check)

    def others(done: set[int] = {m["id"] for m in watched}) -> None:   # noqa: B006 - bound once, read only
        with session_scope() as s:
            for m in s.scalars(select(Machine).where(Machine.id.not_in(done or {0}))):
                record_live(s, m, None, warnings(s, m, None))

    await asyncio.to_thread(others)
    return pushed


async def monitor_forever() -> None:
    import logging

    log = logging.getLogger(__name__)
    while True:
        await asyncio.sleep(MONITOR_SECONDS)
        try:
            await monitor_once()
        except Exception:  # noqa: BLE001 - the watch must keep going
            log.exception("machine booking monitor failed")
