"""算力 / 终端 (ADR-201): the owner's own machines and shared terminals on them.

`router` (admin only, see auth.token.ADMIN_ONLY): machines, enrolment codes, terminals and the agent in them.
`public`: what a machine needs to join (setup script with a one-time code, the enrolment report) and the machine
agent's own calls (its token). `ws`: the live terminal for the browser.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Header, Path, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from starlette.background import BackgroundTask

from app.auth import limits
from app.auth.token import bearer, role_for
from app.config import get_settings
from app.db import session_scope
from app.models import Machine, MachineShare, TerminalSession
from app.services import bookings as booking_svc
from app.services import machines as machine_svc
from app.services import terminal as terminal_svc
from app.services.audit import audit
from app.services.errors import DomainError
from app.services.hf_relay import relays
from app.services.terminal_hub import check as check_machine
from app.services.terminal_hub import hub

router = APIRouter(tags=["machines"])
public = APIRouter(tags=["machines"])
ws_router = APIRouter()


# --------------------------------------------------------------------------- models


class MachineOut(BaseModel):
    id: int
    name: str
    os: str
    connection: str
    addresses: list[str]
    port: int
    username: str
    host_key_pinned: bool
    info: dict[str, Any]
    notes: str
    online: bool | None
    last_ok_at: datetime | None
    last_error: str
    open_terminals: int
    booking_now: dict[str, Any] | None = None
    booking_next: dict[str, Any] | None = None
    hf_relay: dict[str, Any] | None = None   # ADR-211: None = off
    created_at: datetime


class HfRelayIn(BaseModel):
    enabled: bool


class MachineIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    os: str = Field(pattern="^(linux|macos|windows)$")
    address: str = Field(min_length=1, max_length=253)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(min_length=1, max_length=100)
    notes: str = Field(default="", max_length=2000)


class MachinePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    notes: str | None = Field(default=None, max_length=2000)
    addresses: list[str] | None = None


class EnrollCodeIn(BaseModel):
    os: str = Field(pattern="^(linux|macos|windows)$")
    connection: str = Field(pattern="^(ssh|agent)$")
    base_url: str = Field(min_length=8, max_length=300)
    name: str = Field(default="", max_length=100)


class EnrollCodeOut(BaseModel):
    code: str
    expires_at: datetime
    command: str
    base_url: str
    os: str
    connection: str


class CheckOut(BaseModel):
    ok: bool
    detail: str


class TerminalIn(BaseModel):
    machine_id: int
    cols: int = Field(default=120, ge=20, le=500)
    rows: int = Field(default=32, ge=5, le=200)


class TerminalListOut(BaseModel):
    id: int
    machine_id: int | None
    machine_name: str
    status: str
    closed_reason: str
    controller: str
    agent: dict[str, Any]
    live: bool
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None


class TerminalOut(TerminalListOut):
    machine_os: str
    connection: str
    cols: int
    rows: int
    output_chars: int
    messages: list[dict[str, Any]]
    waiting_confirm: int | None


class AgentStartIn(BaseModel):
    goal: str = Field(min_length=1, max_length=8000)
    agent_id: str | None = None
    max_steps: int = Field(default=terminal_svc.DEFAULT_MAX_STEPS, ge=1, le=terminal_svc.MAX_STEPS)
    confirm_danger: bool | None = None


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=8000)
    quote: str = Field(default="", max_length=8000)
    agent_id: str | None = None


class HandBackIn(BaseModel):
    extra_steps: int = Field(default=0, ge=0, le=terminal_svc.MAX_STEPS)


class TerminalSettingsIn(BaseModel):
    confirm_danger: bool


class PublicKeyOut(BaseModel):
    public_key: str


# --------------------------------------------------------------------------- helpers


def _machine_out(db: Any, m: Machine) -> dict[str, Any]:
    open_count = db.scalar(select(func.count()).select_from(TerminalSession)
                           .where(TerminalSession.machine_id == m.id, TerminalSession.status == "open")) or 0
    online: bool | None = hub.online(m.id) if m.connection == "agent" else None
    return {"id": m.id, "name": m.name, "os": m.os, "connection": m.connection, "addresses": list(m.addresses or []),
            "port": m.port, "username": m.username, "host_key_pinned": bool(m.host_key), "info": dict(m.info or {}),
            "notes": m.notes, "online": online, "last_ok_at": m.last_ok_at, "last_error": m.last_error,
            "open_terminals": int(open_count), "booking_now": booking_svc.brief(booking_svc.current(db, m.id)),
            "booking_next": booking_svc.brief(booking_svc.upcoming(db, m.id)),
            "hf_relay": relays.status(m.id, bool((m.info or {}).get("hf_relay"))), "created_at": m.created_at}


def _terminal_out(sid: int, *, full: bool = True) -> dict[str, Any]:
    with session_scope() as s:
        row = terminal_svc.get(s, sid)
        out = terminal_svc.session_out(s, row, live={"connected": sid in hub.lives})
        if not full:
            out["messages"] = []
        return out


async def _db(fn: Any, *args: Any) -> Any:
    return await run_in_threadpool(fn, *args)


def _act(sid: int, fn: Any, *args: Any, **kwargs: Any) -> str:
    """Run an owner action on a session; returns the controller afterwards."""
    with session_scope() as s:
        row = terminal_svc.get(s, sid)
        fn(s, row, *args, **kwargs)
        return row.controller


# --------------------------------------------------------------------------- machines


@router.get("/machines", response_model=list[MachineOut])
def list_machines() -> list[dict[str, Any]]:
    with session_scope() as s:
        return [_machine_out(s, m) for m in s.scalars(select(Machine).order_by(Machine.id))]


@router.get("/machines/public-key", response_model=PublicKeyOut)
def platform_public_key() -> dict[str, str]:
    """The platform's SSH public key, for adding a machine by hand (the setup scripts install it themselves)."""
    return {"public_key": machine_svc.public_key()}


@router.post("/machines/enroll-codes", response_model=EnrollCodeOut)
def new_enroll_code(body: EnrollCodeIn) -> dict[str, Any]:
    """A one-time code (one hour) and the one line to paste on the machine."""
    with session_scope() as s:
        out = machine_svc.new_code(s, base_url=body.base_url, os_name=body.os, connection=body.connection,
                                   name=body.name)
        machine_svc.public_key()   # made now, so the setup script never waits for it
        cmd = machine_svc.one_liners({"base_url": out["base_url"], "os": body.os}, out["code"])
        audit(s, action="machine.enroll_code", target_type="machine", target_id="new",
              after={"os": body.os, "connection": body.connection, "name": body.name})
        return {**out, "command": next(iter(cmd.values()))}


@router.post("/machines", response_model=MachineOut, status_code=201)
def add_machine(body: MachineIn) -> dict[str, Any]:
    """Add an SSH machine by hand (its host key is pinned on the first connection)."""
    with session_scope() as s:
        if s.scalar(select(Machine).where(Machine.name == body.name.strip())) is not None:
            raise DomainError("已经有同名的机器", status=409, code="duplicate_name")
        addresses = machine_svc._clean_addresses([body.address])
        if not addresses:
            raise DomainError("地址不对：填 Tailscale IP（100.x.x.x）或机器名", status=422, code="bad_address")
        m = Machine(name=body.name.strip(), os=body.os, connection="ssh", addresses=addresses, port=body.port,
                    username=body.username.strip(), notes=body.notes, info={})
        s.add(m)
        s.flush()
        audit(s, action="machine.add", target_type="machine", target_id=m.id,
              after={"name": m.name, "os": m.os, "addresses": addresses, "username": m.username})
        return _machine_out(s, m)


@router.patch("/machines/{machine_id}", response_model=MachineOut)
def edit_machine(machine_id: int, body: MachinePatch) -> dict[str, Any]:
    with session_scope() as s:
        m = s.get(Machine, machine_id)
        if m is None:
            raise DomainError("machine not found", status=404, code="not_found")
        if body.name is not None:
            m.name = body.name.strip()
        if body.notes is not None:
            m.notes = body.notes
        if body.addresses is not None:
            m.addresses = machine_svc._clean_addresses(body.addresses)
        m.updated_at = func.now()
        audit(s, action="machine.edit", target_type="machine", target_id=m.id,
              after=body.model_dump(exclude_none=True))
        return _machine_out(s, m)


@router.delete("/machines/{machine_id}", status_code=204)
async def delete_machine(machine_id: int) -> Response:
    """Forget a machine: its terminals close, the agent's token stops working. (The platform's public key stays in
    the machine's authorized_keys until removed there; the page says how.)"""
    for sid, live in list(hub.lives.items()):
        if live.machine_id == machine_id:
            await hub.close(sid, "机器已从平台删除")

    def delete() -> None:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            if m is None:
                raise DomainError("machine not found", status=404, code="not_found")
            terminal_svc.close_all_open(s, "机器已从平台删除", machine_id)
            audit(s, action="machine.delete", target_type="machine", target_id=m.id, before={"name": m.name})
            s.delete(m)

    await _db(delete)
    await relays.disable(machine_id)
    hub.links.pop(machine_id, None)
    booking_svc.forget_gpu(machine_id)
    return Response(status_code=204)


@router.post("/machines/{machine_id}/hf-relay", response_model=MachineOut)
async def set_hf_relay(machine_id: int, body: HfRelayIn) -> dict[str, Any]:
    """ADR-211 HF 中转: the machine downloads from Hugging Face through this PC (SSH remote forward)."""

    def save() -> None:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            if m is None:
                raise DomainError("machine not found", status=404, code="not_found")
            if body.enabled and (m.connection != "ssh" or m.os == "windows"):
                raise DomainError("HF 中转只支持 SSH 接入的 Linux / Mac 机器", status=422, code="hf_relay_unsupported")
            info = dict(m.info or {})
            if body.enabled:
                info["hf_relay"] = True
            else:
                info.pop("hf_relay", None)
            m.info = info
            m.updated_at = func.now()
            audit(s, action="machine.hf_relay", target_type="machine", target_id=m.id,
                  after={"enabled": body.enabled})

    await _db(save)
    if body.enabled:
        relays.enable(machine_id)
    else:
        await relays.disable(machine_id)

    def out() -> dict[str, Any]:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            assert m is not None
            return _machine_out(s, m)

    return await _db(out)


@router.post("/machines/{machine_id}/check", response_model=CheckOut)
async def check(machine_id: int) -> dict[str, Any]:
    return await check_machine(machine_id, hub)


# --------------------------------------------------------------------------- terminals


@router.get("/terminals", response_model=list[TerminalListOut])
def list_terminals(status: str | None = Query(default=None, pattern="^(open|closed)$"),
                   limit: int = Query(default=30, ge=1, le=200)) -> list[dict[str, Any]]:
    with session_scope() as s:
        q = select(TerminalSession).order_by(TerminalSession.id.desc()).limit(limit)
        if status:
            q = q.where(TerminalSession.status == status)
        out = []
        for row in s.scalars(q):
            item = terminal_svc.session_out(s, row, live={"connected": row.id in hub.lives})
            item["messages"] = []
            out.append(item)
        return out


@router.post("/terminals", response_model=TerminalOut, status_code=201)
async def open_terminal(body: TerminalIn) -> dict[str, Any]:
    sid = await hub.open(body.machine_id, body.cols, body.rows)
    return await _db(_terminal_out, sid)


@router.get("/terminals/{sid}", response_model=TerminalOut)
async def get_terminal(sid: int) -> dict[str, Any]:
    return await _db(_terminal_out, sid)


@router.get("/terminals/{sid}/log")
async def terminal_log(sid: int) -> Response:
    """The whole session as plain text (who typed what), for download."""
    def read() -> tuple[str, str]:
        with session_scope() as s:
            row = terminal_svc.get(s, sid)
            return row.machine_name, terminal_svc.full_log(s, sid)

    name, text = await _db(read)
    return Response(text, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="terminal-{sid}.txt"'})


def _not_draining() -> None:
    from app.services import drain

    with session_scope() as s:
        if drain.active(s):
            raise DomainError("平台在等空闲后安全重建，暂时不开始新的 Agent 工作；重建完（通常几分钟）再点，"
                              "或者在页面顶部的横幅上取消等待", status=409, code="draining")


async def _owner_action(sid: int, fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    controller = await _db(lambda: _act(sid, fn, *args, **kwargs))
    hub.set_controller(sid, controller)
    return await _db(_terminal_out, sid)


@router.post("/terminals/{sid}/agent", response_model=TerminalOut)
async def start_agent(sid: int, body: AgentStartIn) -> dict[str, Any]:
    """让 Agent 做: the agent works toward the goal in this terminal, one command at a time, while you watch."""
    if sid not in hub.lives:
        raise DomainError("终端没有连着（已关闭或平台重启过）：重新打开一个", status=409, code="not_connected")
    await _db(_not_draining)
    return await _owner_action(sid, terminal_svc.start_agent, goal=body.goal, agent_id=body.agent_id,
                               max_steps=body.max_steps, confirm_danger=body.confirm_danger)


@router.post("/terminals/{sid}/instruct", response_model=TerminalOut)
async def instruct(sid: int, body: TextIn) -> dict[str, Any]:
    return await _owner_action(sid, terminal_svc.instruct, body.text)


class NudgeIn(BaseModel):
    text: str = Field(default="", max_length=terminal_svc.NUDGE_NOTE_CHARS)


@router.post("/terminals/{sid}/nudge", response_model=TerminalOut)
async def nudge(sid: int, body: NudgeIn | None = None) -> dict[str, Any]:
    """催一下 (ADR-221): the agent looks at the screen again now, says what it is doing and waiting for, goes on."""
    if sid not in hub.lives:
        raise DomainError("终端没有连着（已关闭或平台重启过）：重新打开一个", status=409, code="not_connected")
    return await _owner_action(sid, terminal_svc.nudge, body.text if body else "")


@router.post("/terminals/{sid}/takeover", response_model=TerminalOut)
async def take_over(sid: int) -> dict[str, Any]:
    return await _owner_action(sid, terminal_svc.take_over)


@router.post("/terminals/{sid}/handback", response_model=TerminalOut)
async def hand_back(sid: int, body: HandBackIn | None = None) -> dict[str, Any]:
    if sid not in hub.lives:
        raise DomainError("终端没有连着（已关闭或平台重启过）：重新打开一个", status=409, code="not_connected")
    return await _owner_action(sid, terminal_svc.hand_back, extra_steps=(body.extra_steps if body else 0))


@router.post("/terminals/{sid}/stop-agent", response_model=TerminalOut)
async def stop_agent(sid: int) -> dict[str, Any]:
    return await _owner_action(sid, terminal_svc.stop_agent)


@router.post("/terminals/{sid}/steps/{msg_id}/allow", response_model=TerminalOut)
async def allow_step(sid: int, msg_id: int) -> dict[str, Any]:
    return await _owner_action(sid, terminal_svc.decide, msg_id, True)


@router.post("/terminals/{sid}/steps/{msg_id}/deny", response_model=TerminalOut)
async def deny_step(sid: int, msg_id: int) -> dict[str, Any]:
    return await _owner_action(sid, terminal_svc.decide, msg_id, False)


@router.post("/terminals/{sid}/ask", response_model=TerminalOut)
async def ask(sid: int, body: AskIn) -> dict[str, Any]:
    """问 Agent: a question about the screen, optionally quoting part of it. Answered in words, nothing is typed."""
    return await _owner_action(sid, terminal_svc.ask, question=body.question, quote=body.quote,
                               agent_id=body.agent_id)


@router.post("/terminals/{sid}/settings", response_model=TerminalOut)
async def terminal_settings(sid: int, body: TerminalSettingsIn) -> dict[str, Any]:
    def change(s: Any, row: TerminalSession) -> None:
        terminal_svc._set_agent(row, confirm_danger=body.confirm_danger)
        audit(s, action="terminal.settings", target_type="terminal", target_id=row.id,
              after={"confirm_danger": body.confirm_danger})

    return await _owner_action(sid, change)


@router.post("/terminals/{sid}/close", response_model=TerminalOut)
async def close_terminal(sid: int) -> dict[str, Any]:
    await hub.close(sid, "你关闭了终端")
    return await _db(_terminal_out, sid)


# --------------------------------------------------------------------------- the browser's live terminal


@ws_router.websocket("/ws/terminals/{sid}")
async def terminal_ws(ws: WebSocket, sid: int) -> None:
    """First message {"token"}; then the server sends {"t":"o","d":text} (screen), {"t":"s"} (state changed:
    re-read the session), {"t":"closed"}; the browser sends {"t":"i","d":keys} and {"t":"r","cols","rows"}."""
    host = ws.client.host if ws.client else None
    if limits.locked_out(host):
        await ws.close(code=4429)
        return
    await ws.accept()
    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=10)
        token = json.loads(raw).get("token")
    except Exception:  # noqa: BLE001 - anything but a token message
        token = None
    if role_for(token if isinstance(token, str) else None) != "admin":
        limits.record_auth_failure(host)
        await ws.close(code=4401)
        return
    sub = hub.subscribe(sid)
    if sub is None:
        def tail() -> str:
            with session_scope() as s:
                terminal_svc.get(s, sid)
                return terminal_svc.full_log(s, sid)[-200_000:]
        try:
            text = await _db(tail)
        except DomainError:
            await ws.close(code=4404)
            return
        with contextlib.suppress(Exception):
            await ws.send_json({"t": "o", "d": text.replace("\n", "\r\n")})
            await ws.send_json({"t": "closed"})
            await ws.close()
        return
    queue, ring = sub

    async def pump() -> None:
        if ring:
            await ws.send_json({"t": "o", "d": ring})
        while True:
            item = await queue.get()
            batch = [item]
            while not queue.empty() and len(batch) < 200:
                batch.append(queue.get_nowait())
            text = "".join(str(b["d"]) for b in batch if b["t"] == "o")
            if text:
                await ws.send_json({"t": "o", "d": text})
            for b in batch:
                if b["t"] != "o":
                    await ws.send_json(b)
                    if b["t"] == "closed":
                        return

    sender = asyncio.create_task(pump())
    try:
        while not sender.done():
            receive = asyncio.create_task(ws.receive_text())
            done, _ = await asyncio.wait({receive, sender}, return_when=asyncio.FIRST_COMPLETED)
            if receive not in done:
                receive.cancel()
                break
            try:
                msg = json.loads(receive.result())
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("t") == "i" and isinstance(msg.get("d"), str):
                await hub.type(sid, msg["d"][:65536])
            elif msg.get("t") == "r":
                with contextlib.suppress(TypeError, ValueError):
                    await hub.resize(sid, int(msg.get("cols") or 0), int(msg.get("rows") or 0))
    except WebSocketDisconnect:
        pass
    finally:
        sender.cancel()
        hub.unsubscribe(sid, queue)
        with contextlib.suppress(Exception):
            await ws.close()


# --------------------------------------------------------------------------- joining, and the machine agent


def _code_guard(request: Request) -> None:
    if limits.locked_out(limits.client_ip(request)):
        raise DomainError("too many wrong codes; wait 10 minutes", status=429, code="locked_out")


@public.get("/machine-setup/setup.sh", response_class=Response)
def setup_sh(request: Request, code: str = Query(min_length=8, max_length=64)) -> Response:
    """The macOS / Linux setup script for a one-time code (from the 算力 page)."""
    _code_guard(request)
    with session_scope() as s:
        text = machine_svc.setup_script(s, code, "sh")
    if text is None:
        limits.record_auth_failure(limits.client_ip(request))
        return Response("echo '接入码无效或已过期：在平台「算力」页重新生成接入命令' >&2; exit 1\n", status_code=403,
                        media_type="text/x-shellscript")
    return Response(text, media_type="text/x-shellscript; charset=utf-8")


@public.get("/machine-setup/setup.ps1", response_class=Response)
def setup_ps1(request: Request, code: str = Query(min_length=8, max_length=64)) -> Response:
    _code_guard(request)
    with session_scope() as s:
        text = machine_svc.setup_script(s, code, "ps1")
    if text is None:
        limits.record_auth_failure(limits.client_ip(request))
        return Response("Write-Error '接入码无效或已过期：在平台「算力」页重新生成接入命令'\n", status_code=403,
                        media_type="text/plain")
    return Response(text, media_type="text/plain; charset=utf-8")


# The short address the owner types on the machine (ADR-201): https://<pc>.ts.net/api/m/<code>. The code already
# says which system it is for, so one address serves the macOS / Linux or the Windows script.
short = APIRouter(tags=["machines"])


@short.get("/m/{code}", response_class=Response)
def setup_short(request: Request, code: str = Path(min_length=8, max_length=64)) -> Response:
    """The setup script for a one-time code, picked by the system the code was made for."""
    _code_guard(request)
    with session_scope() as s:
        entry = machine_svc.peek_code(s, code)
    if entry is None:
        limits.record_auth_failure(limits.client_ip(request))
        return Response("接入码无效或已过期：在平台「算力」页重新生成接入命令\n", status_code=403,
                        media_type="text/plain; charset=utf-8")
    return setup_ps1(request, code) if entry.get("os") == "windows" else setup_sh(request, code)


@public.get("/machine-setup/agent.py", response_class=Response)
def agent_program(request: Request, code: str = Query(min_length=8, max_length=64)) -> Response:
    """The machine agent itself (standard-library Python), downloaded by the setup script."""
    _code_guard(request)
    with session_scope() as s:
        ok = machine_svc.peek_code(s, code) is not None
    if not ok:
        limits.record_auth_failure(limits.client_ip(request))
        raise DomainError("bad or expired code", status=403, code="bad_code")
    return Response(machine_svc.agent_program(), media_type="text/x-python; charset=utf-8")


@public.post("/machine-setup/enroll")
def enroll(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """The setup script reports the machine. Answers {machine_id, name, token (agent only)}."""
    _code_guard(request)
    try:
        with session_scope() as s:
            m, token = machine_svc.enroll(s, str(body.get("code") or ""), body)
            audit(s, action="machine.enroll", target_type="machine", target_id=m.id,
                  after={"name": m.name, "os": m.os, "connection": m.connection, "addresses": m.addresses})
            return {"machine_id": m.id, "name": m.name, "token": token}
    except DomainError as exc:
        if exc.code == "bad_code":
            limits.record_auth_failure(limits.client_ip(request))
        raise


def _agent_machine(request: Request, authorization: str | None) -> int:
    host = limits.client_ip(request)
    if limits.locked_out(host):
        raise DomainError("locked out", status=429, code="locked_out")
    with session_scope() as s:
        m = machine_svc.by_agent_token(s, bearer(authorization))
        if m is None:
            limits.record_auth_failure(host)
            raise DomainError("机器令牌无效：这台机器可能已从平台删除，重新跑一次接入命令", status=401,
                              code="bad_token")
        return m.id


@public.post("/machine-agent/hello")
async def agent_hello(request: Request, body: dict[str, Any],
                      authorization: str | None = Header(default=None)) -> dict[str, Any]:
    machine_id = await _db(_agent_machine, request, authorization)

    def update() -> None:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            if m is not None:
                info = dict(m.info or {})
                for k in ("hostname", "gpu", "cpu", "memory", "os_version", "shell", "tailscale_ip"):
                    if body.get(k):
                        info[k] = str(body[k])[:300]
                info["agent_version"] = str(body.get("version") or "")[:20]
                m.info = info
                m.last_ok_at = func.now()
                m.last_error = ""

    await _db(update)
    await hub.agent_hello(machine_id)
    return {"ok": True, "machine_id": machine_id}


@public.get("/machine-agent/ping")
async def agent_ping(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """The agent's --check: is the token good (changes nothing, takes no keystrokes)."""
    machine_id = await _db(_agent_machine, request, authorization)
    return {"ok": True, "machine_id": machine_id}


@public.get("/machine-agent/poll")
async def agent_poll(request: Request, wait: float = Query(default=25, ge=0, le=50),
                     authorization: str | None = Header(default=None)) -> dict[str, Any]:
    machine_id = await _db(_agent_machine, request, authorization)
    return {"actions": await hub.agent_poll(machine_id, wait)}


@public.post("/machine-agent/events")
async def agent_events(request: Request, body: dict[str, Any],
                       authorization: str | None = Header(default=None)) -> dict[str, Any]:
    machine_id = await _db(_agent_machine, request, authorization)
    events = body.get("events")
    unknown = hub.agent_events(machine_id, events if isinstance(events, list) else [])
    return {"ok": True, "drop": unknown}


# --------------------------------------------------------------------------- the timetable (ADR-202)


class BookingIn(BaseModel):
    who: str = Field(min_length=1, max_length=60)
    purpose: str = Field(default="", max_length=500)
    start_at: datetime
    end_at: datetime


class BookingOut(BaseModel):
    id: int
    who: str
    purpose: str
    start_at: datetime
    end_at: datetime
    source: str
    mine: bool
    can_cancel: bool
    on_now: bool


class GpuOut(BaseModel):
    ok: bool
    at: datetime
    error: str
    gpus: list[dict[str, Any]]
    processes: list[dict[str, Any]]


class MachineStatusOut(BaseModel):
    state: str   # booked / busy / idle
    now: dict[str, Any] | None
    next: dict[str, Any] | None
    gpu: GpuOut | None
    gpu_busy: bool | None
    agent_working: bool
    warnings: list[dict[str, Any]]
    open_terminals: int
    at: datetime


class ScheduleOut(BaseModel):
    machine: dict[str, Any]
    bookings: list[BookingOut]
    status: MachineStatusOut
    share_label: str = ""
    timezone: str


class ShareIn(BaseModel):
    label: str = Field(default="", max_length=60)
    machine_user: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9._-]*$")


class ShareOut(BaseModel):
    id: int
    machine_id: int
    label: str
    machine_user: str
    token: str
    created_at: datetime
    last_used_at: datetime | None
    revoked: bool


def _range(start: datetime | None, days: int) -> tuple[datetime, datetime]:
    begin = start or (booking_svc._now() - timedelta(days=1))
    begin = begin if begin.tzinfo else begin.replace(tzinfo=UTC)
    return begin, begin + timedelta(days=days)


async def _schedule(machine_id: int, start: datetime | None, days: int, *, share_id: int | None = None,
                    fresh: bool = False, label: str = "") -> dict[str, Any]:
    def machine() -> dict[str, Any]:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            if m is None:
                raise DomainError("machine not found", status=404, code="not_found")
            return {"id": m.id, "name": m.name, "os": m.os, "connection": m.connection,
                    "addresses": list(m.addresses or []), "port": m.port or 22, "username": m.username,
                    "host_key": m.host_key, "gpu_model": str((m.info or {}).get("gpu") or "")}

    mdict = await _db(machine)
    gpu = await booking_svc.gpu_reading(mdict, fresh=fresh)
    begin, end = _range(start, days)
    owner = share_id is None

    def read() -> dict[str, Any]:
        with session_scope() as s:
            m = s.get(Machine, machine_id)
            if m is None:
                raise DomainError("machine not found", status=404, code="not_found")
            now = booking_svc._now()
            rows = booking_svc.between(s, machine_id, begin, end)
            return {"machine": {"id": m.id, "name": m.name, "os": m.os, "gpu_model": mdict["gpu_model"]},
                    "bookings": [booking_svc.booking_out(b, share_id=share_id, owner=owner, now=now) for b in rows],
                    "status": booking_svc.status(s, m, gpu, owner=owner, now=now), "share_label": label,
                    "timezone": get_settings().digest_timezone}

    return await _db(read)


@router.get("/machines/{machine_id}/schedule", response_model=ScheduleOut)
async def machine_schedule(machine_id: int, start: datetime | None = None,
                           days: int = Query(default=8, ge=1, le=62), fresh: bool = False) -> dict[str, Any]:
    """The timetable from `start` (default: yesterday) for `days`, and whether the machine is busy now."""
    return await _schedule(machine_id, start, days, fresh=fresh)


@router.post("/machines/{machine_id}/bookings", response_model=BookingOut, status_code=201)
def book(machine_id: int, body: BookingIn) -> dict[str, Any]:
    now = booking_svc._now()   # read once: the clock can step back between two reads (lessons 10o)
    with session_scope() as s:
        b = booking_svc.create(s, machine_id, who=body.who, purpose=body.purpose, start_at=body.start_at,
                               end_at=body.end_at, now=now)
        audit(s, action="machine.book", target_type="machine", target_id=machine_id,
              after={"booking": b.id, "who": b.who, "start_at": b.start_at.isoformat(),
                     "end_at": b.end_at.isoformat()})
        return booking_svc.booking_out(b, now=now)


@router.delete("/machines/{machine_id}/bookings/{booking_id}", response_model=BookingOut)
def unbook(machine_id: int, booking_id: int) -> dict[str, Any]:
    now = booking_svc._now()
    with session_scope() as s:
        b = booking_svc.cancel(s, machine_id, booking_id, now=now)
        audit(s, action="machine.unbook", target_type="machine", target_id=machine_id,
              after={"booking": b.id, "who": b.who})
        return booking_svc.booking_out(b, now=now)


@router.get("/machines/{machine_id}/shares", response_model=list[ShareOut])
def list_shares(machine_id: int) -> list[dict[str, Any]]:
    with session_scope() as s:
        rows = s.scalars(select(MachineShare).where(MachineShare.machine_id == machine_id,
                                                    MachineShare.revoked_at.is_(None)).order_by(MachineShare.id))
        return [booking_svc.share_out(x) for x in rows]


@router.post("/machines/{machine_id}/shares", response_model=ShareOut, status_code=201)
def make_share(machine_id: int, body: ShareIn) -> dict[str, Any]:
    """A link for one other person: they see this machine's timetable and book time, nothing else."""
    with session_scope() as s:
        share = booking_svc.new_share(s, machine_id, body.label, body.machine_user)
        audit(s, action="machine.share", target_type="machine", target_id=machine_id,
              after={"share": share.id, "label": share.label})
        return booking_svc.share_out(share)


@router.delete("/machines/{machine_id}/shares/{share_id}", status_code=204)
def stop_share(machine_id: int, share_id: int) -> Response:
    """The link stops working at once; bookings made through it stay (cancel them on the timetable)."""
    with session_scope() as s:
        share = s.get(MachineShare, share_id)
        if share is None or share.machine_id != machine_id:
            raise DomainError("没有这个分享链接", status=404, code="not_found")
        share.revoked_at = booking_svc._now()
        audit(s, action="machine.unshare", target_type="machine", target_id=machine_id,
              after={"share": share.id, "label": share.label})
    return Response(status_code=204)


# The share link's own calls: no login, the token in the path is the key, and it reaches one machine's timetable.
share_router = APIRouter(tags=["machines"])


def _share(request: Request, token: str) -> tuple[int, int, str]:
    host = limits.client_ip(request)
    if limits.locked_out(host):
        raise DomainError("试错太多次，10 分钟后再试", status=429, code="locked_out")
    with session_scope() as s:
        share = booking_svc.share_by_token(s, token)
        if share is None:
            limits.record_auth_failure(host)
            raise DomainError("这个链接无效或已停用：问机器的主人要新链接", status=404, code="bad_link")
        share.last_used_at = booking_svc._now()
        return share.id, share.machine_id, share.label


@share_router.get("/shared-machines/{token}", response_model=ScheduleOut)
async def shared_schedule(request: Request, token: str = Path(min_length=8, max_length=64),
                          start: datetime | None = None,
                          days: int = Query(default=8, ge=1, le=62), fresh: bool = False) -> dict[str, Any]:
    share_id, machine_id, label = await _db(_share, request, token)
    return await _schedule(machine_id, start, days, share_id=share_id, fresh=fresh, label=label)


@share_router.post("/shared-machines/{token}/bookings", response_model=BookingOut, status_code=201)
def shared_book(request: Request, body: BookingIn, token: str = Path(min_length=8, max_length=64)) -> dict[str, Any]:
    share_id, machine_id, label = _share(request, token)
    now = booking_svc._now()
    with session_scope() as s:
        b = booking_svc.create(s, machine_id, who=body.who, purpose=body.purpose, start_at=body.start_at,
                               end_at=body.end_at, source="share", share_id=share_id, now=now)
        audit(s, action="machine.book", target_type="machine", target_id=machine_id, actor_type="share",
              actor_id=f"share:{label or share_id}",
              after={"booking": b.id, "who": b.who, "start_at": b.start_at.isoformat(),
                     "end_at": b.end_at.isoformat()})
        return booking_svc.booking_out(b, share_id=share_id, now=now)


@share_router.delete("/shared-machines/{token}/bookings/{booking_id}", response_model=BookingOut)
def shared_unbook(request: Request, booking_id: int, token: str = Path(min_length=8, max_length=64)) -> dict[str, Any]:
    share_id, machine_id, label = _share(request, token)
    now = booking_svc._now()
    with session_scope() as s:
        b = booking_svc.cancel(s, machine_id, booking_id, share_id=share_id, now=now)
        audit(s, action="machine.unbook", target_type="machine", target_id=machine_id,
              actor_type="share", actor_id=f"share:{label or share_id}", after={"booking": b.id, "who": b.who})
        return booking_svc.booking_out(b, share_id=share_id, now=now)


# --------------------------------------------------------------------------- ADR-204: tasks on the machines


class TaskMachinesIn(BaseModel):
    machine_ids: list[int] = Field(default_factory=list, max_length=4)
    goal: str = Field(default="", max_length=2000)
    enabled: bool = True


@router.get("/machines/for-task/{task_id}")
def task_machines_get(task_id: int) -> dict[str, Any]:
    """The task's target machines, what to run there, and its current (or last) machine stage."""
    from app.services import task_machines as tm
    from app.services.tasks import get_task

    with session_scope() as s:
        task = get_task(s, task_id)
        meta = task.metadata_json or {}
        return {"machine_ids": [int(x) for x in meta.get("machines") or [] if str(x).isdigit()],
                "goal": str(meta.get("machine_goal") or ""), "enabled": not meta.get("machine_off"),
                "stage": tm.stage_out(task)}


@router.put("/machines/for-task/{task_id}")
def task_machines_set(task_id: int, body: TaskMachinesIn) -> dict[str, Any]:
    from app.services import task_machines as tm
    from app.services.tasks import get_task

    with session_scope() as s:
        task = get_task(s, task_id, lock=True)
        if tm.stage(task) is not None:
            raise DomainError("正在机器上运行：先等它跑完（或暂停任务）再改", status=409, code="machine_busy")
        before = {k: (task.metadata_json or {}).get(k) for k in ("machines", "machine_goal", "machine_off")}
        tm.set_target(s, task, body.machine_ids, body.goal, body.enabled)
        audit(s, action="task.machines", target_type="task", target_id=task.id, before=before,
              after={"machines": body.machine_ids, "goal": body.goal[:300], "enabled": body.enabled})
    return task_machines_get(task_id)


@public.get("/machine-code/{token}", response_class=FileResponse)
def machine_code(request: Request, token: str = Path(min_length=20, max_length=64)) -> Response:
    """A task's code as a git bundle, for its machines to fetch while its machine stage runs (ADR-204). The token
    is random per stage and stops working when the stage ends; a wrong one counts as a failed login."""
    import shutil
    import tempfile

    from app.services import gitrepo
    from app.services import task_machines as tm

    _code_guard(request)
    with session_scope() as s:
        task = tm.by_token(s, token)
        ref = tm.bundle_ref(s, task) if task is not None else None
    if ref is None:
        limits.record_auth_failure(limits.client_ip(request))
        raise DomainError("这个取代码地址无效或已过期", status=404, code="not_found")
    project_id, branch, sha = ref
    tmp = tempfile.mkdtemp(prefix="aiops-bundle-")
    path = f"{tmp}/code.bundle"
    try:
        gitrepo.git(gitrepo.repo_path(project_id), "bundle", "create", "-q", path, f"refs/heads/{branch}")
    except (gitrepo.GitError, OSError) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise DomainError(f"打包代码失败：{exc}"[:300], status=500, code="bundle_failed") from exc
    return FileResponse(path, media_type="application/octet-stream", filename=f"task-{sha[:8]}.bundle",
                        background=BackgroundTask(shutil.rmtree, tmp, True))
