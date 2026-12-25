"""Push a short message to a webhook when something needs the human (Phase 5 notifications).

Two channels, either or both (ADR-146): browser / home-screen app push (services/webpush.py, no
account needed, switched on per device from the panel), and a webhook: NOTIFY_WEBHOOK_URL in .env
or the address saved from the panel's phone-access page. One JSON body works with Bark (iOS push: title/body/url),
Slack incoming webhooks (text), Discord (content) and generic receivers. Messages are collected
while a transaction runs and sent only after it commits, from a background thread, so a rolled
back change never notifies and a slow receiver never blocks the worker. Delivery is best effort
(two attempts); the approval inbox stays the source of truth.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import AppSetting

log = logging.getLogger("aiops.notify")

APPROVAL_TITLES = {
    "tool": "工具审批：Agent 想执行一个命令",
    "final": "最终审批：任务可以合并了",
    "plan": "计划审批：任务等你确认后开工",
    "breakdown": "拆解审批：目标拆好了，等你确认",
    "escalation": "需要你决定：审核多轮未通过",
}
# An approval that waits for a person: a new one, or one the delegate agent / the platform could not decide.
ASKS = ("approval.requested", "approval.delegate_skipped", "approval.auto_approve_failed")
STATE_TITLES = {"failed": "任务失败", "blocked": "任务被阻塞", "completed": "任务已合并"}


def self_handled(reason: str) -> bool:
    """A block the platform clears by itself (ADR-093): waiting for a plan / API limit or a platform cap to free
    up (ADR-077). A task over its own budget needs a person, so it is still pushed."""
    return reason.startswith("provider_limit") or (reason.startswith("usage_limit") and
                                                    not reason.startswith("usage_limit: task #"))


def build(task_id: int, title: str, event_type: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The message for one event, or None when the event does not need the human."""
    base = get_settings().notify_base_url.rstrip("/")
    head: str | None = None
    detail = ""
    if event_type in ASKS:
        event_type = "approval.requested"
        head = APPROVAL_TITLES.get(str(payload.get("category")))
        detail = "打开审批箱处理"
    elif event_type == "task.state_changed" and payload.get("to") in STATE_TITLES \
            and not payload.get("auto_retry") \
            and not (payload.get("to") == "blocked" and self_handled(str(payload.get("reason") or ""))):
        head = STATE_TITLES[str(payload["to"])]
        detail = str(payload.get("reason") or "")[:300]
    if head is None:
        return None
    body = f"#{task_id} {title}" + (f"\n{detail}" if detail else "")
    # ADR-225: an approval's push opens that very card
    approval_id = payload.get("approval_id") if event_type == "approval.requested" else None
    url = f"{base}/approvals?focus={approval_id}" if approval_id else f"{base}/tasks/{task_id}"
    return {**message(head, body, url, event_type), "task_id": task_id}


def message(head: str, body: str, url: str, event_type: str) -> dict[str, Any]:
    return {"title": head, "body": body, "url": url, "event": event_type,
            "text": f"{head}\n{body}\n{url}", "content": f"{head}\n{body}\n{url}", "group": "AI Ops Centre"}


def collect_page(session: Session, head: str, body: str, path: str, event_type: str) -> None:
    """A push that is not about a task: opens `path` on the panel. Sent after the commit, not in quiet hours."""
    if not enabled(session) or in_quiet_hours(session):
        return
    url = get_settings().notify_base_url.rstrip("/") + path
    session.info.setdefault("aiops_notify", []).append(message(head, body, url, event_type))


def in_quiet_hours(session: Session, now: datetime | None = None) -> bool:
    from zoneinfo import ZoneInfo

    from app.services import runtime_settings
    from app.services.assignment import parse_work_hours

    window = parse_work_hours(runtime_settings.get(session, "push_quiet_hours"))
    if window is None:
        return False
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo(str(runtime_settings.get(session, "digest_timezone"))))
    minute, (start, end) = local.hour * 60 + local.minute, window
    return start <= minute < end if start < end else (minute >= start or minute < end)


WEBHOOK_KEY = "notify_webhook"


def webhook_url(session: Session | None = None) -> str:
    """The address saved on the phone-access page wins over NOTIFY_WEBHOOK_URL in .env."""
    def read(db: Session) -> str:
        row = db.get(AppSetting, WEBHOOK_KEY)
        saved = row.value.get("url") if row is not None and isinstance(row.value, dict) else None
        return str(saved or get_settings().notify_webhook_url or "")
    if session is not None:
        return read(session)
    try:
        with session_scope() as db:
            return read(db)
    except Exception:  # noqa: BLE001 - no database (e.g. a tool run outside the stack): .env only
        return get_settings().notify_webhook_url


def enabled(session: Session | None = None) -> bool:
    """Is any channel set up: a webhook or at least one device with push switched on."""
    from app.services import webpush

    def check(db: Session) -> bool:
        return bool(webhook_url(db)) or bool(webpush.devices(db))
    if session is not None:
        return check(session)
    try:
        with session_scope() as db:
            return check(db)
    except Exception:  # noqa: BLE001
        return bool(get_settings().notify_webhook_url)


def collect(session: Session, task_id: int, title: str, event_type: str, payload: dict[str, Any]) -> None:
    if not enabled(session):
        return
    queued = session.info.get("aiops_notify", [])
    if event_type.startswith("approval.") and payload.get("approval_id"):
        # ADR-232: decided at once by the platform or handed to an agent (ADR-131, ADR-134): nobody needs to hear
        # of it. approval.delegate_skipped asks again when the agent leaves it to the person.
        card = f"/approvals?focus={payload['approval_id']}"
        queued[:] = [m for m in queued if not str(m.get("url", "")).endswith(card)]
    msg = build(task_id, title, event_type, payload)
    if msg is not None and in_quiet_hours(session):
        return   # ADR-117: asleep; the morning digest lists failures, blocks and approvals waiting
    if msg is not None:
        session.info.setdefault("aiops_notify", []).append(msg)


def send(msg: dict[str, Any]) -> bool:
    """Every channel that is set up; True when at least one delivered."""
    return any(send_report(msg).values())


def send_report(msg: dict[str, Any]) -> dict[str, bool]:
    """Per channel: {"webhook": delivered, "webpush": delivered to at least one device}. Unset channels left out."""
    from app.services import webpush

    out: dict[str, bool] = {}
    try:
        with session_scope() as db:
            url = webhook_url(db)
            ok, n = webpush.send(db, msg)
            if n:
                out["webpush"] = ok > 0
    except Exception as exc:  # noqa: BLE001
        log.warning("push to devices failed: %s", type(exc).__name__)
        url = get_settings().notify_webhook_url
    if url:
        out["webhook"] = send_webhook(url, msg)
    return out


def send_webhook(url: str, msg: dict[str, Any]) -> bool:
    data = json.dumps(msg, ensure_ascii=False).encode()
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/json; charset=utf-8"})
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - operator-configured URL
                if 200 <= resp.status < 300:
                    return True
        except Exception as exc:  # noqa: BLE001
            # Never log the URL: push keys (Bark, Slack) live in it.
            log.warning("notification attempt %s failed: %s", attempt, type(exc).__name__)
    return False


def _dispatch(messages: list[dict[str, Any]]) -> None:
    for msg in messages:
        send(msg)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return   # a savepoint ended, not the transaction: what is collected goes out once it is really committed
    messages = session.info.pop("aiops_notify", None)
    if messages:
        threading.Thread(target=_dispatch, args=(messages,), daemon=True, name="aiops-notify").start()


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    if session.in_nested_transaction():
        return   # only the savepoint is undone; what was collected before it still happened
    session.info.pop("aiops_notify", None)
