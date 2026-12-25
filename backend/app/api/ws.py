"""WebSocket notifications. Not a durable log: clients reconnect with ?after_id= and/or
backfill via GET /api/v1/events (spec §6.1, §12).

Authentication (ADR-058): the client sends {"token": "..."} as its first message, so the token never
appears in a URL (URLs end up in nginx and uvicorn access logs). The old ?token= query parameter
still works for scripts, but the web UI no longer uses it."""

import asyncio
import contextlib
import json
import threading
import time
from functools import partial

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select, text

from app.auth import limits
from app.auth.token import token_ok
from app.db import session_scope
from app.models import TaskEvent
from app.services import idle
from app.services.events import event_to_dict

router = APIRouter()


def _fetch(project_id: int | None, after_id: int) -> list[dict]:
    with session_scope() as s:
        q = select(TaskEvent).where(TaskEvent.id > after_id).order_by(TaskEvent.id).limit(200)
        if project_id is not None:
            q = q.where(TaskEvent.project_id == project_id)
        return [event_to_dict(e) for e in s.scalars(q)]


# ADR-193: not every change writes a task event (deleting a task, editing a project, an agent's health, a
# setting, an approval decided elsewhere). Without an event the pages only caught up on their next poll, so the
# overview could show a count the board no longer had. Every couple of seconds the socket also compares a cheap
# fingerprint of what the pages show and, when it moved, sends {"event_type": "data.changed", "parts": [...]}.
# ADR-229: one fingerprint per part, so the browser re-reads what shows that part and not everything
# (frontend/src/features/liveKeys.ts maps the parts to queries; an unknown part there means everything).
# ADR-254: app_settings also holds clocks ("this worker was alive at …"), written every minute. They are left out:
# each of them made every open page re-read everything although nothing on it had changed.
PARTS: dict[str, str] = {
    "work": """
  (SELECT string_agg(id || ':' || project_id || ':' || state || ':' || priority || ':' || version
                     || ':' || md5(title || state_reason), ',' ORDER BY id) FROM tasks),
  (SELECT string_agg(id || ':' || md5(name || settings_json::text), ',' ORDER BY id) FROM projects),
  (SELECT string_agg(id || ':' || status, ',' ORDER BY id) FROM approvals WHERE status = 'pending'),
  (SELECT count(*) || ':' || coalesce(max(id), 0) FROM approvals),
  (SELECT count(*) || ':' || coalesce(max(id), 0) FROM agent_runs),
  (SELECT string_agg(id || ':' || status, ',' ORDER BY id) FROM agent_runs WHERE status IN ('running', 'queued'))""",
    "setup": """
  (SELECT string_agg(id || ':' || enabled || ':' || health || ':' || md5(config_json::text || models_json::text),
                     ',' ORDER BY id)
     FROM agent_instances),
  (SELECT count(*) || ':' || coalesce(max(feedback_at)::text, '') FROM model_choices WHERE feedback <> ''),
  (SELECT string_agg(key || ':' || md5(value::text), ',' ORDER BY key) FROM app_settings
     WHERE key NOT IN ('self_repair_log', 'release_check', 'idle_person_seen', 'ci_agents', 'agent_health_checked_at',
                       'auto_upgrade_state', 'stale_sweep_last', 'cpu_spikes') AND key NOT LIKE 'worker_seen:%')""",
    "talk": """
  (SELECT count(*) || ':' || coalesce(max(id), 0) FROM conversation_messages),
  (SELECT string_agg(id::text, ',' ORDER BY id) FROM conversation_messages WHERE status = 'pending'),
  (SELECT string_agg(id || ':' || (data->'live'->'ask'->>'request_id'), ',' ORDER BY id)
     FROM conversation_messages WHERE status = 'running' AND data->'live'->'ask' IS NOT NULL),
  (SELECT string_agg(id::text, ',' ORDER BY id) FROM conversation_messages
     WHERE role = 'operator' AND data->>'confirm' = 'pending')""",
    "lessons": "\n  (SELECT string_agg(id || ':' || status, ',' ORDER BY id) FROM lessons)",
}
FINGERPRINT_SQL = text("SELECT " + ", ".join(f"md5(concat_ws('|',{body}\n)) AS {name}" for name, body in PARTS.items()))
FINGERPRINT_EVERY_SECONDS = 2.0


def fingerprints() -> dict[str, str]:
    with session_scope() as s:
        return {k: str(v or "") for k, v in s.execute(FINGERPRINT_SQL).mappings().one().items()}


_shared: tuple[float, dict[str, str]] | None = None
_shared_lock = threading.Lock()


def shared_fingerprints() -> dict[str, str]:
    """One comparison for all open pages (ADR-254): they all ask the same thing every two seconds."""
    global _shared
    with _shared_lock:
        now = time.monotonic()
        if _shared is None or now - _shared[0] >= FINGERPRINT_EVERY_SECONDS * 0.9:
            _shared = (now, fingerprints())
        return _shared[1]


def fingerprint() -> str:
    return "|".join(fingerprints().values())


AUTH_TIMEOUT_SECONDS = 10.0


async def _first_message_token(ws: WebSocket) -> str | None:
    """The first message must be {"token": "..."}; anything else (or nothing within the timeout) fails."""
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=AUTH_TIMEOUT_SECONDS)
        msg = json.loads(raw)
    except (TimeoutError, WebSocketDisconnect, ValueError, KeyError):
        return None
    token = msg.get("token") if isinstance(msg, dict) else None
    return token if isinstance(token, str) else None


async def _until_closed(ws: WebSocket) -> None:
    """The page sends nothing more after its token; this ends when it is gone. Without it a closed page was only
    noticed at the next message, and its loop kept asking the database until then (ADR-254)."""
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            await ws.receive()   # raises once the disconnect has been received


def _rest() -> tuple[bool, bool]:
    """(asleep, quiet), as the page is told."""
    return idle.watch.asleep, idle.watch.quiet


def _wake_page(gone: asyncio.Task[None], told: tuple[bool, bool]) -> bool:
    return gone.done() or _rest() != told


async def _stream(ws: WebSocket, project_id: int | None) -> None:
    host = ws.client.host if ws.client else None
    if limits.locked_out(host):
        await ws.close(code=4429)
        return
    token = ws.query_params.get("token")
    await ws.accept()
    if token is None:
        token = await _first_message_token(ws)
    if not token_ok(token):
        limits.record_auth_failure(host)
        with contextlib.suppress(WebSocketDisconnect):   # closed before it said who it is
            await ws.close(code=4401)
        return
    cursor = int(ws.query_params.get("after_id") or 0)
    seen = await run_in_threadpool(shared_fingerprints)
    checked = asyncio.get_running_loop().time()
    gone = asyncio.create_task(_until_closed(ws))
    told = (False, False)
    try:
        while not gone.done():
            rest = _rest()
            if rest != told:   # the page then slows (quiet) or stops (asleep) its own polling too (ADR-254)
                told = rest
                await ws.send_json({"event_id": cursor, "event_type": "idle", "asleep": told[0], "quiet": told[1]})
            events = await run_in_threadpool(_fetch, project_id, cursor)
            for event in events:
                await ws.send_json(event)
                cursor = event["event_id"]
            now = asyncio.get_running_loop().time()
            if now - checked >= FINGERPRINT_EVERY_SECONDS:
                checked = now
                current = await run_in_threadpool(shared_fingerprints)
                parts = [k for k, v in current.items() if v != seen.get(k)]
                # Also when task events came along: they say nothing about the other parts (ADR-229).
                if parts:
                    await ws.send_json({"event_id": cursor, "event_type": "data.changed", "parts": parts})
                seen = current
            if not events:
                await idle.watch.nap(1.0, "pages", stop=partial(_wake_page, gone, told))
    except (WebSocketDisconnect, RuntimeError):   # RuntimeError: sending after the close was received
        return
    finally:
        gone.cancel()


@router.websocket("/ws/projects/{project_id}")
async def project_ws(ws: WebSocket, project_id: int) -> None:
    await _stream(ws, project_id)


@router.websocket("/ws/all")
async def all_ws(ws: WebSocket) -> None:
    await _stream(ws, None)
