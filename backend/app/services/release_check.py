"""After every update, and once a day, the platform reads through itself (ADR-253).

An update used to be checked by whether it starts. Whether every page's data still loads was found out by the owner
opening it. Here each read-only address of the api is asked once, with the newest real tasks, projects, conversations
and so on; one that breaks is asked again, so an error that is really there has been seen twice and gets its fix task
(selfrepair). Nothing is changed, no agent is asked and nothing leaves this process."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import (
    AgentInstance,
    AgentRun,
    AppSetting,
    Conversation,
    Machine,
    Project,
    Review,
    Task,
    VideoNote,
)
from app.services import selfrepair

log = logging.getLogger(__name__)
KEY = "release_check"
API = "/api/v1"
AGAIN = timedelta(days=1)
FIRST = 60.0    # seconds after the start: the pages the owner has open come first
LOOK = 600.0
ONE = 60.0      # seconds for one answer
PAUSE = 0.2
NEWEST = 3      # of each kind of thing
# Left out: other programs' addresses (their own tokens), live streams and downloads, the owner's folders, and the ones
# that ask an agent's program or a machine something.
SKIP = re.compile(r"^/(ext|ci|machine-\w+|shared-machines|video-job|upgrader|selfcheck|health|projects/browse)(/|$)"
                  r"|/(stream|export)$|\.jsonl$|\.zip$|\.md$|^/agents/models$|^/agents/\{agent_id\}/|/frames/|/log$")
IDS: dict[str, Any] = {"task_id": Task.id, "run_id": AgentRun.id, "project_id": Project.id,
                       "conv_id": Conversation.id, "review_id": Review.id, "agent_id": AgentInstance.id,
                       "machine_id": Machine.id, "video_id": VideoNote.id}


def last(session: Session) -> dict[str, Any] | None:
    row = session.get(AppSetting, KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else None


def due(session: Session, now: datetime | None = None) -> bool:
    from app.services import runtime_settings

    if not runtime_settings.get(session, "self_repair"):
        return False
    seen = last(session)
    return seen is None or seen.get("version") != selfrepair.code_version() or \
        datetime.fromisoformat(str(seen["at"])) < (now or datetime.now(UTC)) - AGAIN


def addresses(session: Session, paths: dict[str, Any]) -> list[tuple[str, str]]:
    """(address as documented, address to ask), for every read-only one that needs nothing we do not have."""
    newest: dict[str, list[Any]] = {}
    out: list[tuple[str, str]] = []
    for path, methods in paths.items():
        name = path.removeprefix(API)
        if "get" not in methods or not path.startswith(API) or SKIP.search(name):
            continue
        need = [p["name"] for p in methods["get"].get("parameters", []) if p.get("required")]
        if not need:
            out.append((name, name))
        elif len(need) == 1 and need[0] in IDS:
            key = need[0]
            if key not in newest:
                newest[key] = list(session.scalars(select(IDS[key]).order_by(IDS[key].desc()).limit(NEWEST)))
            q = "" if f"{{{key}}}" in name else f"?{key}={{{key}}}"
            out += [(name, (name + q).replace(f"{{{key}}}", str(i))) for i in newest[key]]
    return out


async def _status(app: Any, address: str) -> int:
    """Ask our own app, without the network. 599 = no answer in time."""
    path, _, query = address.partition("?")
    got = {"status": 500}
    asked = False

    async def receive() -> dict[str, Any]:
        nonlocal asked
        if asked:
            await asyncio.sleep(ONE)
            return {"type": "http.disconnect"}
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            got["status"] = int(message["status"])

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": API + path, "raw_path": (API + path).encode(), "query_string": query.encode(), "root_path": "",
             "headers": [(b"host", b"release-check"),
                         (b"authorization", f"Bearer {get_settings().admin_token}".encode())],
             "client": ("release-check", 0), "server": ("release-check", 80)}
    try:
        await asyncio.wait_for(app(scope, receive, send), ONE)
    except TimeoutError:
        return 599
    except Exception:  # noqa: BLE001 - the app has answered 500 and noted it (main.unexpected)
        return 500
    return got["status"]


async def run_once(app: Any, *, pause: float = PAUSE) -> dict[str, Any]:
    started = datetime.now(UTC)

    def plan() -> list[tuple[str, str]]:
        with session_scope() as s:
            return addresses(s, app.openapi()["paths"])

    todo = await asyncio.to_thread(plan)
    failed: dict[str, int] = {}
    for name, address in todo:
        status = await _status(app, address)
        if status >= 500 and await _status(app, address) >= 500:
            failed[name] = status
        await asyncio.sleep(pause)
    result = {"version": selfrepair.code_version(), "at": started.isoformat(), "checked": len(todo),
              "failed": [{"path": k, "status": v} for k, v in failed.items()]}

    def save() -> None:
        with session_scope() as s:
            row = s.get(AppSetting, KEY)
            if row is None:
                s.add(AppSetting(key=KEY, value=result, updated_by="platform"))
            else:
                row.value = result

    await asyncio.to_thread(save)
    log.info("release check: %s addresses, %s broken", len(todo), len(failed))
    return result


async def forever(app: Any) -> None:
    def is_due() -> bool:
        with session_scope() as s:
            return due(s)

    await asyncio.sleep(FIRST)
    while True:
        try:
            if await asyncio.to_thread(is_due):
                await run_once(app)
        except Exception:  # noqa: BLE001
            log.exception("the release check itself failed")
        await asyncio.sleep(LOOK)
