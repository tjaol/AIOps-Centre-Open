import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.config import get_settings
from app.models import AgentInstance, AgentRun, Approval, AppSetting, Job, Project, Task, UsageRecord
from app.services import (
    attention,
    client_errors,
    digest,
    limits,
    quota,
    retention,
    runtime_settings,
    selfrepair,
    stale,
    stats,
    waiting,
    waiting_on,
)
from app.services.assignment import active_run_count, backlog_count, in_work_hours
from app.services.audit import audit
from app.services.seed import seed_demo
from app.services.tasks import on_hold, scheduled_at, scheduled_ready

router = APIRouter(tags=["system"])


@router.get("/dashboard")
def dashboard(db: Session = DB) -> dict[str, Any]:
    states: dict[str, int] = {st: n for st, n in db.execute(select(Task.state, func.count()).group_by(Task.state))}
    limited = waiting.limited_until(db)
    agents = [
        {"id": a.id, "display_name": a.display_name, "provider_id": a.provider_id, "adapter": a.adapter,
         "enabled": a.enabled, "health": a.health, "active_runs": active_run_count(db, a.id),
         "max_concurrency": a.max_concurrency,
         # ADR-063: this account's own real usage and cap (0 = only the provider-wide limit applies).
         "tokens_24h": limits.agent_tokens_24h(db, a.id), "token_limit": limits.agent_token_limit(a.config_json or {}),
         # ADR-079: the account reported its plan / API limit; when the platform tries it again.
         "limited_until": limited.get(a.id),
         # ADR-080: tasks this agent has in hand (assigned to develop or review and not finished yet).
         "backlog": backlog_count(db, a.id, "developer") + backlog_count(db, a.id, "reviewer"),
         # ADR-108: outside its working hours it takes no new work.
         "off_hours": not in_work_hours(a),
         # ADR-220: the Claude account's plan quota (5-hour / 7-day) as last read; None for other agents.
         "quota": quota.view(db, a)}
        for a in db.scalars(select(AgentInstance).order_by(AgentInstance.id))
    ]
    usage = db.execute(select(
        UsageRecord.provider, func.count(), func.sum(UsageRecord.input_tokens),
        func.sum(UsageRecord.output_tokens), func.count(UsageRecord.estimated_cost),
    ).group_by(UsageRecord.provider)).all()
    return {
        "projects": db.scalar(select(func.count()).select_from(Project)),
        "task_states": states,
        # ADR-197: tasks still in awaiting_approval whose approval is given (waiting for the local CI agent or
        # merging). The overview counts them under 审核/CI instead of 待批, as the board does.
        "delivering": waiting_on.approved_count(db),
        "pending_approvals": db.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending")),
        "running_runs": db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.status == "running")),
        "failed_runs": db.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.status == "failed")),
        # ADR-180: the overview's 失败 / 阻塞 tile shows the last 7 days; the all-time number only ever grows.
        "failed_runs_7d": db.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.status == "failed", AgentRun.started_at >= datetime.now(UTC) - timedelta(days=7))),
        "stale_sweep": stale.last_sweep(db),
        # ADR-193: the 失败 / 阻塞 tile counts every project; name the projects so the number can be found on the board.
        "problem_projects": _problem_projects(db),
        "queued_jobs": db.scalar(select(func.count()).select_from(Job).where(Job.status == "queued")),
        "agents": agents,
        "usage": [{"provider": p, "records": n, "input_tokens": i, "output_tokens": o,
                   "cost_known_records": c} for p, n, i, o, c in usage],
        "limits_24h": [limits.usage_last_24h(db, p) for p in ("claude_code", "codex")],
        "on_hold": on_hold(db),
        # ADR-089: tasks set to start later, so the overview can say how many and when the next one starts.
        "scheduled": _scheduled(db),
    }


def _problem_projects(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(
        select(Project.id, Project.name, Task.state, func.count())
        .join(Task, Task.project_id == Project.id)
        .where(Task.state.in_(("failed", "blocked")))
        .group_by(Project.id, Project.name, Task.state)
        .order_by(Project.id)).all()
    out: dict[int, dict[str, Any]] = {}
    for pid, name, state, count in rows:
        entry = out.setdefault(pid, {"project_id": pid, "name": name, "failed": 0, "blocked": 0})
        entry[state] = count
    return list(out.values())


def _scheduled(db: Session) -> dict[str, Any]:
    times = sorted(at for t in db.scalars(scheduled_ready())
                   if (at := scheduled_at(t)) is not None)
    return {"count": len(times), "next_at": times[0].isoformat() if times else None}


# Settings the operator may want to see (spec §11.9). Secret values are never returned, only whether set.
SAFE_SETTINGS = (
    "real_agent_fallback", "test_timeout_seconds",
    "test_sandbox", "test_memory_mb", "test_max_file_mb", "job_lease_seconds", "job_max_attempts",
    "max_artifact_bytes", "enable_demo", "workspace_root",
)
CREDENTIAL_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_B", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                  "CODEX_API_KEY", "NOTIFY_WEBHOOK_URL", "OBSERVER_TOKEN", "GITHUB_TOKEN")


@router.get("/attention")
def needs_attention(db: Session = DB) -> dict[str, Any]:
    """Things a person should look at now: stuck runs, failures, old approvals, limits (ADR-045)."""
    return {"items": attention.attention_items(db)}


@router.get("/reports/digest")
def report_digest(hours: int = 24, db: Session = DB) -> dict[str, Any]:
    """What happened in the last `hours` hours: merged, still stuck, approvals waiting, per-agent usage (ADR-073)."""
    if not 1 <= hours <= 24 * 30:
        raise HTTPException(422, "hours must be between 1 and 720")
    return digest.digest(db, hours)


@router.get("/reports/digest.md", response_class=Response,
            responses={200: {"content": {"text/markdown": {}}, "description": "The digest as Markdown"}})
def report_digest_markdown(hours: int = 24, db: Session = DB) -> Response:
    """The same digest as Markdown, links pointing at NOTIFY_BASE_URL (ADR-073)."""
    if not 1 <= hours <= 24 * 30:
        raise HTTPException(422, "hours must be between 1 and 720")
    text = digest.to_markdown(digest.digest(db, hours), get_settings().notify_base_url)
    return Response(text, media_type="text/markdown; charset=utf-8")


@router.get("/preflight")
def preflight(db: Session = DB) -> dict[str, Any]:
    """Before leaving it running overnight (ADR-099): what will and will not happen by itself."""
    from app.services.preflight import preflight as run

    return run(db)


@router.get("/system/upgrade")
def upgrade_status(db: Session = DB) -> dict[str, Any]:
    """The automatic upgrade (ADR-186): is the PC program running, what it last did."""
    from app.services import upgrade

    return upgrade.view(db)


@router.get("/system/drain")
def drain_status(db: Session = DB) -> dict[str, Any]:
    """ADR-206: is the platform waiting for a quiet moment to rebuild (the banner), what it waits on, past rebuilds."""
    from app.services import drain
    from app.services.terminal_hub import hub

    return drain.view(db, live_viewers=hub.viewers())


@router.post("/system/presence")
def presence() -> dict[str, bool]:
    """ADR-254: a person is using a page (mouse, keyboard, touch; at most once a minute). The login check has already
    woken the platform by the time this answers."""
    from app.services import idle

    return {"asleep": idle.watch.asleep}


@router.post("/system/drain/stop")
def drain_stop(db: Session = DB) -> dict[str, Any]:
    """The banner's 取消等待: new work starts again now; the rebuild script sees it and gives up without rebuilding."""
    from app.services import drain

    drain.stop(db, by="owner")
    audit(db, action="system.drain_stop", target_type="setting", target_id=drain.STATE_KEY)
    return drain.view(db)


@router.get("/selfcheck")
def selfcheck(fresh: bool = False, db: Session = DB) -> dict[str, Any]:
    """Is the platform itself healthy (ADR-128): database, workers, each agent, key settings, disk.
    `fresh`: ask the agents' programs again, also when they answered within the last minute."""
    from app.services.selfcheck import selfcheck as run

    return run(db, fresh=fresh)


class SelfRepairItem(BaseModel):
    signature: str
    where: str
    source: str   # job / api / worker / web / extension
    error: str
    count: int
    first_seen: datetime
    last_seen: datetime
    # watching / waiting / no_project / fixing / pull / fixed / again / unfixed / stuck / environment / old / ignored
    status: str
    fix_task_id: int | None
    pull_request_url: str | None


class ReleaseCheckFailure(BaseModel):
    path: str
    status: int


class ReleaseCheck(BaseModel):
    version: str
    at: datetime
    checked: int
    failed: list[ReleaseCheckFailure]


class BusyProgram(BaseModel):
    name: str
    percent: int   # of one core


class BusyAddress(BaseModel):
    address: str
    times: int
    seconds: float


class CpuSpike(BaseModel):
    at: datetime
    percent: int   # of one core, the highest reading
    seconds: int | None   # None: still going on, or the api was restarted meanwhile
    processes: list[BusyProgram]
    answering: list[str]
    busiest: list[BusyAddress]


class SelfRepairOut(BaseModel):
    on: bool
    project_id: int | None   # the project with the platform's own code; without it errors are only listed
    made_today: int
    daily_max: int
    release: ReleaseCheck | None
    items: list[SelfRepairItem]
    cpu: list[CpuSpike]   # ADR-257: when the api was above one core and what ran then, newest first


class IgnoreIn(BaseModel):
    on: bool = True


@router.get("/self-repair", response_model=SelfRepairOut)
def self_repair(db: Session = DB) -> dict[str, Any]:
    """ADR-253: the errors the platform found in itself, how far each one is, and the check after the last update."""
    return selfrepair.view(db)


@router.post("/self-repair/{signature}/fix")
def self_repair_fix(signature: str, db: Session = DB) -> dict[str, int]:
    return {"task_id": selfrepair.fix_now(db, signature)}


@router.post("/self-repair/{signature}/ignore", status_code=204)
def self_repair_ignore(signature: str, body: IgnoreIn, db: Session = DB) -> Response:
    selfrepair.ignore(db, signature, body.on)
    return Response(status_code=204)


@router.post("/client-errors")
def client_errors_in(body: client_errors.ClientErrorsIn, db: Session = DB) -> dict[str, int]:
    """What broke in the platform's own pages, sent by the page itself (features/errors.ts)."""
    return {"noted": client_errors.take(db, "web", body)}


@router.get("/stats/agents")
def agent_stats(days: int = 30, db: Session = DB) -> dict[str, Any]:
    """Per-agent outcomes over the last `days` days (ADR-042)."""
    if not 1 <= days <= 365:
        raise HTTPException(422, "days must be between 1 and 365")
    return stats.agent_stats(db, days)


@router.get("/me")
def whoami(request: Request) -> dict[str, str]:
    return {"role": getattr(request.state, "role", "admin")}


@router.get("/settings")
def settings_view(db: Session = DB) -> dict[str, Any]:
    s = get_settings()
    return {
        "settings": {name: getattr(s, name) for name in SAFE_SETTINGS},
        # Changeable from the browser by the admin (ADR-025); everything else is .env only.
        "editable": runtime_settings.view(db),
        "credentials": {name: bool(os.environ.get(name)) for name in CREDENTIAL_ENV},
        "admin_token_is_default": s.admin_token in ("change-me", "change-me-to-a-long-random-string"),
        "observer_enabled": len(s.observer_token) >= 16,
        "edit_hint": "Change values in .env, then: docker compose up -d",
    }


@router.patch("/settings")
def settings_update(changes: dict[str, Any] = Body(...), db: Session = DB) -> dict[str, Any]:
    """Change editable settings. Send {"key": value}; {"key": null} goes back to the .env default."""
    out = runtime_settings.update(db, changes, actor="admin")
    if "approval_delegate_agent" in changes or "approval_policy" in changes:
        from app.workflows.delegate import sweep_pending

        sweep_pending(db)   # ADR-131/132: what is already waiting goes to the agent too
    return {"editable": out}


@router.post("/maintenance/log-cleanup")
def log_cleanup(dry_run: bool = True, db: Session = DB) -> dict[str, Any]:
    """Run the log retention clean-up now. Defaults to a dry run that only counts."""
    return retention.purge(db, dry_run=dry_run, actor="admin")


@router.post("/demo/seed")
def demo_seed(db: Session = DB) -> dict[str, int]:
    if not get_settings().enable_demo:
        raise HTTPException(403, "demo seed disabled")
    return seed_demo(db)


# ---- Phone access (ADR-145) -------------------------------------------------------------------
# The phone reaches the panel through the owner's own Tailscale network (`tailscale serve`, never
# funnel). Tailscale runs on the host, outside Docker, so scripts/phone-access.ps1 switches it on or
# off there and reports the address here; the panel shows it with a QR code. Stored in app_settings
# under its own key (not one of the EDITABLE settings, so the settings form never shows it).
PHONE_KEY = "phone_access"
_TS_URL = re.compile(r"^https://[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\.ts\.net$")
WEAK_TOKENS = ("change-me", "change-me-to-a-long-random-string")


def token_strength(token: str) -> str:
    """default (must change), short (under 16 characters) or ok. Same rule as the self-check."""
    return "default" if token in WEAK_TOKENS else "short" if len(token) < 16 else "ok"


def _phone_view(db: Session) -> dict[str, Any]:
    row = db.get(AppSetting, PHONE_KEY)
    value = row.value if row is not None and isinstance(row.value, dict) else {}
    s = get_settings()
    return {
        "url": value.get("url") or None,
        "updated_at": row.updated_at.isoformat() if row is not None else None,
        "token": token_strength(s.admin_token),
        "multi_user": s.multi_user_enabled,
    }


@router.get("/phone-access")
def phone_access(db: Session = DB) -> dict[str, Any]:
    """Is phone access on, at which address, and is the admin token strong enough to use remotely."""
    return _phone_view(db)


@router.put("/phone-access")
def phone_access_set(body: dict[str, Any] = Body(...), db: Session = DB) -> dict[str, Any]:
    """scripts/phone-access.ps1 reports {"url": "https://<pc>.<tailnet>.ts.net"} when it switches on,
    {"url": null} when it switches off. Only Tailscale addresses are accepted."""
    url = body.get("url")
    if url is not None:
        if not isinstance(url, str) or not _TS_URL.match(url.strip().lower().rstrip("/")):
            raise HTTPException(422, "url must look like https://<computer>.<tailnet>.ts.net")
        url = url.strip().lower().rstrip("/")
    row = db.get(AppSetting, PHONE_KEY)
    before = row.value if row is not None else None
    if row is None:
        row = AppSetting(key=PHONE_KEY, value={"url": url}, updated_by="admin")
        db.add(row)
    else:
        row.value = {"url": url}
        row.updated_at = func.now()
    db.flush()
    db.refresh(row)
    audit(db, action="phone_access.set", target_type="setting", target_id=PHONE_KEY,
          before=before if isinstance(before, dict) else None, after={"url": url})
    return _phone_view(db)


# ---- Push notifications (ADR-146) ----------------------------------------------------------------
# Browser / home-screen app push needs no account: each device switches it on from the phone-access
# page. A webhook (Bark etc.) can be pasted there too instead of editing .env and restarting.
_BARK_KEY = re.compile(r"^[A-Za-z0-9]{10,64}$")


def _push_view(db: Session) -> dict[str, Any]:
    from urllib.parse import urlsplit

    from app.services import notify, webpush

    keys = webpush.vapid(db, create=True)
    row = db.get(AppSetting, notify.WEBHOOK_KEY)
    saved = row.value.get("url") if row is not None and isinstance(row.value, dict) else None
    url = notify.webhook_url(db)
    return {
        "public_key": keys["public"] if keys else None,
        "devices": [{"endpoint": d["endpoint"], "label": d.get("label", ""), "created_at": d.get("created_at"),
                     "service": urlsplit(d["endpoint"]).hostname} for d in webpush.devices(db)],
        # The webhook address holds its key: show only which service it goes to.
        "webhook": {"set": bool(url), "source": "saved" if saved else "env" if url else None,
                    "host": urlsplit(url).hostname if url else None},
    }


@router.get("/push")
def push_view(db: Session = DB) -> dict[str, Any]:
    """The key browsers subscribe with, the devices that get pushes, and whether a webhook is set."""
    return _push_view(db)


@router.post("/push/devices")
def push_subscribe(body: dict[str, Any] = Body(...), db: Session = DB) -> dict[str, Any]:
    """A browser's PushSubscription (endpoint + keys) from the phone-access page's switch."""
    from app.services import webpush

    endpoint = body.get("endpoint")
    raw_keys = body.get("keys")
    keys: dict[str, Any] = raw_keys if isinstance(raw_keys, dict) else {}
    if not isinstance(endpoint, str) or not webpush.allowed_endpoint(endpoint):
        raise HTTPException(422, "endpoint must be a browser push service address")
    try:
        webpush.subscribe(db, endpoint, str(keys.get("p256dh", "")), str(keys.get("auth", "")),
                          str(body.get("label") or "")[:80])
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"bad subscription keys: {exc}") from exc
    audit(db, action="push.subscribe", target_type="setting", target_id=webpush.SUBS_KEY,
          after={"service": endpoint.split("/")[2], "label": str(body.get("label") or "")[:80]})
    return _push_view(db)


@router.post("/push/devices/remove")
def push_unsubscribe(body: dict[str, Any] = Body(...), db: Session = DB) -> dict[str, Any]:
    from app.services import webpush

    webpush.unsubscribe(db, body.get("endpoint") if isinstance(body.get("endpoint"), str) else None)
    audit(db, action="push.unsubscribe", target_type="setting", target_id=webpush.SUBS_KEY)
    return _push_view(db)


@router.put("/push/webhook")
def push_webhook(body: dict[str, Any] = Body(...), db: Session = DB) -> dict[str, Any]:
    """{"url": a Bark key, or any https webhook address} or {"url": null} to go back to .env. No restart."""
    from app.services import notify

    url = body.get("url")
    if isinstance(url, str):
        url = url.strip()
        if _BARK_KEY.match(url):
            url = f"https://api.day.app/{url}"
        if not url.startswith("https://") or len(url) > 500 or any(c.isspace() for c in url):
            raise HTTPException(422, "paste a Bark key or an https webhook address")
    elif url is not None:
        raise HTTPException(422, "url must be text or null")
    row = db.get(AppSetting, notify.WEBHOOK_KEY)
    if row is None:
        db.add(AppSetting(key=notify.WEBHOOK_KEY, value={"url": url or None}, updated_by="admin"))
    else:
        row.value = {"url": url or None}
        row.updated_at = func.now()
    db.flush()
    audit(db, action="push.webhook", target_type="setting", target_id=notify.WEBHOOK_KEY,
          after={"set": bool(url)})   # never the address itself: its key is in it
    return _push_view(db)


@router.post("/push/test")
def push_test(db: Session = DB) -> dict[str, Any]:
    """Send a test message on every channel now and say which ones delivered."""
    from app.services import notify

    db.commit()   # the sender reads with its own session
    base = get_settings().notify_base_url.rstrip("/")
    msg = {"title": "AI Ops Centre 测试推送", "body": "收到这条，说明需要你审批时会提醒你。",
           "url": f"{base}/approvals", "event": "test", "group": "AI Ops Centre"}
    msg["text"] = msg["content"] = f"{msg['title']}\n{msg['body']}\n{msg['url']}"
    return {"channels": notify.send_report(msg)}
