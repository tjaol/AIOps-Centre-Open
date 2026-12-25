"""Automatic upgrade of the owner's install after a merge (ADR-186).

The platform runs in Docker on the owner's Windows PC and cannot rebuild itself from inside a container.
A small program on the PC (scripts/auto-upgrade.ps1, installed by double-clicking 自动升级.cmd, run by a
Windows scheduled task every 10 minutes) does the work: it fetches main, asks the platform whether it may
upgrade now, and if so backs up the database, pulls, rebuilds, checks that the platform answers, and rolls
back (code and database) when it does not. It reports the result here; the owner gets a push.

The platform only decides *when*: the switch `auto_upgrade_enabled` (default off) is on, the PC's copy is
behind main without local changes, the target has not failed before, and no agent run is in progress (or the
platform has been busy for AUTO_UPGRADE_MAX_WAIT_HOURS, after which interrupted runs are retried as after a
restart, ADR-157). The program has its own token (projects/.aiops-upgrader.json) that can do nothing else.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AgentRun, AppSetting, Job
from app.services import runtime_settings

log = logging.getLogger(__name__)

TOKEN_KEY = "upgrader_token"
STATE_KEY = "auto_upgrade_state"
AGENT_FILE = ".aiops-upgrader.json"
AUTO_UPGRADE_MAX_WAIT_HOURS = 6
SEEN_FRESH_MINUTES = 30      # the PC program asks every 10 minutes; older than this = not running
HISTORY = 20


def _now() -> datetime:
    return datetime.now(UTC)


def token(session: Session) -> str:
    row = session.get(AppSetting, TOKEN_KEY)
    if row is not None and isinstance(row.value, dict) and row.value.get("token"):
        return str(row.value["token"])
    new = "aiops-up-" + secrets.token_urlsafe(24)
    row = runtime_settings.locked_row(session, TOKEN_KEY, {"token": new}, "platform")
    if not (isinstance(row.value, dict) and row.value.get("token")):
        row.value = {"token": new}
        session.flush()
    return str(row.value["token"])   # another process may have been first


def token_matches(session: Session, given: str | None) -> bool:
    row = session.get(AppSetting, TOKEN_KEY)
    want = row.value.get("token") if row is not None and isinstance(row.value, dict) else None
    return bool(want and given) and hmac.compare_digest(str(want), str(given))


def write_agent_file(session: Session) -> Path | None:
    """projects/.aiops-upgrader.json in the install folder, for scripts/auto-upgrade.ps1."""
    root = get_settings().quick_projects_root
    if not root or not Path(root).is_dir():
        return None
    path = Path(root) / AGENT_FILE
    content = json.dumps({"token": token(session), "api": "/api/v1/upgrader"}, indent=2)
    try:
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
    except OSError:
        log.exception("could not write %s", path)
        return None
    return path


def _state(session: Session) -> dict[str, Any]:
    row = session.get(AppSetting, STATE_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def _save(session: Session, state: dict[str, Any]) -> None:
    row = runtime_settings.locked_row(session, STATE_KEY, {}, "upgrader")
    row.value = state
    row.updated_by = "upgrader"
    session.flush()


def busy(session: Session) -> int:
    """Agent runs and jobs in progress: a rebuild now would cut them off."""
    jobs = session.scalar(select(func.count()).select_from(Job).where(Job.status == "running")) or 0
    runs = session.scalar(select(func.count()).select_from(AgentRun).where(AgentRun.status == "running")) or 0
    return int(max(jobs, runs))


def check(session: Session, *, host: str, head: str, target: str, behind: int, dirty: bool,
          now: datetime | None = None) -> dict[str, Any]:
    """The PC program's question: may I upgrade from `head` to `target` now? Records what it saw."""
    now = now or _now()
    state = _state(session)
    if state.get("target") != target:
        state["target_seen_at"] = now.isoformat()
    state.update({"last_seen": now.isoformat(), "host": host[:100], "head": head[:64], "target": target[:64],
                  "behind": max(0, int(behind)), "dirty": bool(dirty)})
    go, reason = _decide(session, state, now)
    state["last_answer"] = {"go": go, "reason": reason, "at": now.isoformat()}
    if go:
        state["started"] = {"from": head, "to": target, "at": now.isoformat()}
    _save(session, state)
    return {"go": go, "reason": reason}


def _decide(session: Session, state: dict[str, Any], now: datetime) -> tuple[bool, str]:
    if not runtime_settings.get(session, "auto_upgrade_enabled"):
        return False, "自动升级没打开（设置页可以打开）"
    head, target = state.get("head") or "", state.get("target") or ""
    if not target or head == target or not state.get("behind"):
        return False, "已经是最新版本"
    if state.get("dirty"):
        return False, "电脑上的代码有本地改动，为了不覆盖它们，没有自动升级"
    if target in (state.get("failed_targets") or []):
        return False, f"这个版本（{target[:8]}）上次升级失败并已退回，不再自动重试；修好后的新版本会照常升级"
    n = busy(session)
    if n:
        since = datetime.fromisoformat(str(state.get("target_seen_at") or now.isoformat()))
        if now - since < timedelta(hours=AUTO_UPGRADE_MAX_WAIT_HOURS):
            return False, f"有 {n} 个 Agent 任务在运行，等它们做完再升级"
        return True, f"已经等了 {AUTO_UPGRADE_MAX_WAIT_HOURS} 小时还一直有任务在跑：现在升级，被打断的任务会自动重做"
    from app.services import proof

    ci = proof.ci_busy(session)   # ADR-256: a rebuild next to a test run takes the platform away much longer
    if ci:
        since = datetime.fromisoformat(str(state.get("target_seen_at") or now.isoformat()))
        if now - since < timedelta(hours=AUTO_UPGRADE_MAX_WAIT_HOURS):
            return False, f"{ci[0]['text']}，等测试跑完再升级"
    return True, "没有任务在运行，开始升级"


def report(session: Session, *, ok: bool, from_sha: str, to_sha: str, stage: str, message: str,
           rolled_back: bool, duration_s: float, log_tail: str) -> dict[str, Any]:
    """The PC program's result. Failed targets are not tried again automatically."""
    now = _now()
    state = _state(session)
    entry = {"at": now.isoformat(), "ok": ok, "from": from_sha[:64], "to": to_sha[:64], "stage": stage[:40],
             "message": message[:500], "rolled_back": rolled_back, "duration_s": round(duration_s, 1),
             "log": log_tail[-4000:]}
    state["history"] = [entry, *(state.get("history") or [])][:HISTORY]
    state.pop("started", None)
    if ok:
        state["head"] = to_sha[:64]
        state["behind"] = 0
    else:
        failed = [t for t in (state.get("failed_targets") or []) if t != to_sha]
        state["failed_targets"] = [to_sha[:64], *failed][:10]
    _save(session, state)
    _push(entry)
    return entry


def _push(entry: dict[str, Any]) -> None:
    from app.services import notify

    base = get_settings().notify_base_url.rstrip("/")
    short = f"{entry['from'][:8]} → {entry['to'][:8]}"
    if entry["ok"]:
        head, body = "平台已自动升级", f"{short}，用时 {int(entry['duration_s'])} 秒"
    else:
        back = "已退回原来的版本和数据库" if entry["rolled_back"] else "没能自动退回，请看设置页的说明"
        head, body = "平台自动升级失败", f"{short}：{entry['message']}\n{back}"
    url = f"{base}/settings"
    msg = {"title": head, "body": body, "url": url, "event": "platform.upgrade",
           "text": f"{head}\n{body}\n{url}", "content": f"{head}\n{body}\n{url}", "group": "AI Ops Centre"}
    try:
        notify.send(msg)
    except Exception:  # noqa: BLE001 - a push problem must not fail the report
        log.warning("upgrade push failed")


def view(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """For the settings page."""
    now = now or _now()
    state = _state(session)
    seen = state.get("last_seen")
    online = bool(seen) and now - datetime.fromisoformat(str(seen)) < timedelta(minutes=SEEN_FRESH_MINUTES)
    return {
        "enabled": bool(runtime_settings.get(session, "auto_upgrade_enabled")),
        "installed": bool(seen), "online": online, "last_seen": seen, "host": state.get("host"),
        "head": state.get("head"), "target": state.get("target"), "behind": state.get("behind", 0),
        "dirty": bool(state.get("dirty")), "last_answer": state.get("last_answer"),
        "in_progress": state.get("started"), "history": state.get("history") or [],
        "failed_targets": state.get("failed_targets") or [], "busy": busy(session),
    }
