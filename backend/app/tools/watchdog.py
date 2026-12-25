"""Scheduled check that pushes a notification when something needs a person (ADR-047).

Run by scripts/watchdog.sh (launchd, every few minutes) inside the api container:
    python -m app.tools.watchdog [--quiet]
It reads the dashboard's "needs attention" list (ADR-045) and pushes the *problems* (not warnings) to
NOTIFY_WEBHOOK_URL. The same problems are pushed again only after REPEAT_HOURS, so a stuck run does not
buzz the phone every ten minutes. Without NOTIFY_WEBHOOK_URL it only prints.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.db import session_scope
from app.services import attention, notify

REPEAT_HOURS = 6
# Conditions that keep the platform from working are re-sent while they last. A failed task or job is sent
# once: it stays failed until someone acts, and a reminder every six hours would only be noise (ADR-048).
REMIND_KINDS = {"stale_run", "agent_unhealthy", "usage_limit"}
TITLES = {
    "stale_run": "Run 卡住了", "task_failed": "任务失败", "job_failed": "后台作业放弃",
    "agent_unhealthy": "Agent 不健康", "usage_limit": "用量到上限", "task_blocked": "任务被阻塞",
}


def _key(item: dict[str, Any]) -> str:
    ident = item.get("run_id") or item.get("job_id") or item.get("task_id") or item.get("agent_id") \
        or item.get("provider") or ""
    return f"{item['kind']}:{ident}"


def _line(item: dict[str, Any]) -> str:
    head = TITLES.get(item["kind"], item["kind"])
    where = f" #{item['task_id']}" if item.get("task_id") else (f" {item['agent_id']}" if item.get("agent_id") else "")
    extra = ""
    if item["kind"] == "stale_run":
        extra = f"（{item['minutes']} 分钟没有心跳，Worker 可能停了）"
    elif item["kind"] == "usage_limit":
        extra = f" {item['provider']} {item['used']}/{item['limit']} {item['unit']}"
    elif item.get("reason"):
        extra = f"：{str(item['reason'])[:120]}"
    return f"{head}{where}{extra}"


def message(problems: list[dict[str, Any]]) -> dict[str, Any]:
    base = get_settings().notify_base_url.rstrip("/")
    lines = [_line(i) for i in problems[:8]]
    if len(problems) > 8:
        lines.append(f"……还有 {len(problems) - 8} 项")
    title = f"AI Ops Centre：{len(problems)} 个问题需要处理"
    body = "\n".join(lines)
    return {"title": title, "body": body, "url": base + "/", "event": "watchdog", "group": "AI Ops Centre",
            "text": f"{title}\n{body}\n{base}/", "content": f"{title}\n{body}\n{base}/"}


def decide(problems: list[dict[str, Any]], state: dict[str, Any], now: datetime) -> bool:
    """Push when a new problem appears, or an ongoing one (REMIND_KINDS) is still there REPEAT_HOURS later."""
    if not problems:
        return False
    keys = {_key(i) for i in problems}
    if keys - set(state.get("keys", [])):
        return True
    if not any(i["kind"] in REMIND_KINDS for i in problems):
        return False
    last = state.get("sent_at")
    return not last or now - datetime.fromisoformat(last) >= timedelta(hours=REPEAT_HOURS)


def state_path() -> Path:
    return Path(get_settings().workspace_root) / ".watchdog-state.json"


def run(quiet: bool = False, now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    with session_scope() as db:
        items = attention.attention_items(db, now)
        hushed = notify.in_quiet_hours(db, now)
    problems = [i for i in items if i["severity"] == "error"]
    path = state_path()
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}
    if not quiet:
        print(f"{len(items)} item(s) need attention, {len(problems)} problem(s)")
        for i in problems:
            print("  " + _line(i))
    if hushed and problems:
        # ADR-120: quiet hours; nothing is marked as sent, so these go out once the window ends.
        if not quiet:
            print("quiet hours: not pushed now")
    elif decide(problems, state, now):
        if notify.send(message(problems)):
            state = {"sent_at": now.isoformat(), "keys": sorted(_key(i) for i in problems)}
            print("notification sent")
        elif not notify.enabled():
            print("no push channel set up (phone-access page or NOTIFY_WEBHOOK_URL): nothing pushed")
        else:
            print("notification failed (see the api log)")
    elif not problems:
        state = {}  # all clear: the next problem pushes immediately
    try:
        path.write_text(json.dumps(state))
    except OSError as exc:
        print(f"cannot save watchdog state: {exc}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--quiet", action="store_true")
    return run(quiet=ap.parse_args(argv).quiet)


if __name__ == "__main__":
    sys.exit(main())
