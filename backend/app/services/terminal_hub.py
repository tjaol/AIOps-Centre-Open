"""Live terminal connections (ADR-201). Runs inside the api process (there is one, ADR-003), on its event loop.

Each open terminal session has a backend that carries keystrokes in and screen output out:

  SshBackend    asyncssh to the machine (Tailscale address first), with a PTY; the host key must match the
                pinned one.
  AgentBackend  through the machine agent's long poll: keystrokes go into its outbox, output comes back by POST.

The hub keeps the last part of the screen in memory for browsers that join, stores everything in the session
log every half second, and lets `terminal.advance` drive an agent's steps. When the api restarts, every
connection is gone: sessions still marked open are closed with that reason.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import exists, func, select

from app.db import session_scope
from app.models import ConversationMessage, Machine, TerminalSession
from app.services import idle
from app.services import machines as machine_svc
from app.services import terminal as terminal_svc
from app.services.errors import DomainError

log = logging.getLogger(__name__)

RING_CHARS = 256_000
TICK_SECONDS = 0.5
AGENT_ONLINE_SECONDS = 45.0
CONNECT_TIMEOUT = 10.0
BRAINSTORM_TICK_SECONDS = 2.0


@dataclass
class Live:
    sid: int
    machine_id: int
    connection: str
    backend: Any = None
    ring: str = ""
    pending: list[str] = field(default_factory=list)
    subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)
    last_output: float = field(default_factory=time.time)
    total: int = 0
    controller: str = "owner"
    fingerprint: str = ""
    closing: bool = False


@dataclass
class AgentLink:
    machine_id: int
    outbox: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    last_seen: float = 0.0
    polling: int = 0

    def online(self) -> bool:
        return self.polling > 0 or time.time() - self.last_seen < AGENT_ONLINE_SECONDS


# --------------------------------------------------------------------------- backends


class SshBackend:
    def __init__(self, hub: Hub, sid: int) -> None:
        self.hub, self.sid = hub, sid
        self.conn: Any = None
        self.proc: Any = None
        self.reader: asyncio.Task[None] | None = None

    async def open(self, machine: dict[str, Any], cols: int, rows: int) -> None:
        self.conn, _ = await ssh_connect(machine)
        try:   # a machine that lets us in but starts no shell must not hold up the hub's loop
            self.proc = await asyncio.wait_for(
                self.conn.create_process(term_type="xterm-256color", term_size=(cols, rows), encoding="utf-8",
                                         errors="replace"), CONNECT_TIMEOUT + 5)
        except TimeoutError:
            self.conn.close()
            raise DomainError("机器连上了，但没有打开终端（它可能正忙或卡住了）。", code="shell_timeout") from None
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        reason = "远程 shell 已退出"
        try:
            while True:
                data = await self.proc.stdout.read(65536)
                if not data:
                    break
                self.hub.on_output(self.sid, data)
        except Exception as exc:  # noqa: BLE001 - the connection dropped
            reason = f"连接断开：{type(exc).__name__}: {exc}"[:300]
        self.hub.on_closed(self.sid, reason)

    async def write(self, data: str) -> None:
        if self.proc is not None:
            self.proc.stdin.write(data)

    async def resize(self, cols: int, rows: int) -> None:
        if self.proc is not None:
            with contextlib.suppress(Exception):
                self.proc.change_terminal_size(cols, rows)

    async def close(self) -> None:
        if self.reader is not None and self.reader is not asyncio.current_task():
            self.reader.cancel()
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.close()


class AgentBackend:
    def __init__(self, hub: Hub, sid: int, machine_id: int) -> None:
        self.hub, self.sid, self.machine_id = hub, sid, machine_id

    def _link(self) -> AgentLink:
        return self.hub.link(self.machine_id)

    async def open(self, machine: dict[str, Any], cols: int, rows: int) -> None:
        if not self._link().online():
            raise DomainError("这台机器上的小代理不在线：确认机器开着、连着 Tailscale，小代理在运行"
                              "（macOS 上运行一次 ~/.aiops-machine-agent/status.sh 看状态）", status=503,
                              code="agent_offline")
        self._link().outbox.put_nowait({"op": "open", "sid": self.sid, "cols": cols, "rows": rows})

    async def write(self, data: str) -> None:
        self._link().outbox.put_nowait({"op": "input", "sid": self.sid, "data": data})

    async def resize(self, cols: int, rows: int) -> None:
        self._link().outbox.put_nowait({"op": "resize", "sid": self.sid, "cols": cols, "rows": rows})

    async def close(self) -> None:
        self._link().outbox.put_nowait({"op": "close", "sid": self.sid})


def _machine_dict(m: Machine) -> dict[str, Any]:
    return {"id": m.id, "name": m.name, "os": m.os, "connection": m.connection, "addresses": list(m.addresses or []),
            "port": m.port or 22, "username": m.username, "host_key": m.host_key}


async def ssh_connect(machine: dict[str, Any]) -> tuple[Any, str]:
    """(connection, address used). Tries each address; the host key must be the pinned one (or is pinned now)."""
    import asyncssh

    key = await asyncio.to_thread(machine_svc.private_key)
    known: Any = None
    if machine.get("host_key"):
        known = ([asyncssh.import_public_key(machine["host_key"])], [], [])
    errors: list[str] = []
    for addr in machine.get("addresses") or []:
        try:
            conn = await asyncio.wait_for(
                asyncssh.connect(addr, port=int(machine.get("port") or 22), username=machine["username"],
                                 client_keys=[key], known_hosts=known, agent_path=None, keepalive_interval=30,
                                 connect_timeout=CONNECT_TIMEOUT, config=None, preferred_auth="publickey"),
                CONNECT_TIMEOUT + 5)
        except asyncssh.HostKeyNotVerifiable:
            errors.append(f"{addr}：机器的 SSH 身份变了（和接入时记下的不一样），为安全起见没有连。"
                          "确认是同一台机器后，重新跑一次接入命令")
            continue
        except asyncssh.PermissionDenied:
            errors.append(f"{addr}：登录被拒绝，平台的公钥没装好（重新跑一次接入命令）")
            continue
        except (OSError, TimeoutError, asyncssh.Error) as exc:
            errors.append(f"{addr}：{type(exc).__name__} {exc}".strip()[:200])
            continue
        if not machine.get("host_key"):
            pinned = conn.get_server_host_key()
            if pinned is not None:
                await asyncio.to_thread(_pin, int(machine["id"]), pinned.export_public_key().decode().strip())
        await asyncio.to_thread(_mark, int(machine["id"]), "", addr)
        return conn, addr
    detail = "；".join(errors) or "没有可用的地址"
    await asyncio.to_thread(_mark, int(machine["id"]), detail, "")
    raise DomainError(f"连不上 {machine.get('name')}：{detail}", status=502, code="ssh_failed")


def _pin(machine_id: int, host_key: str) -> None:
    with session_scope() as s:
        m = s.get(Machine, machine_id)
        if m is not None and not m.host_key:
            m.host_key = " ".join(host_key.split()[:2])


def _mark(machine_id: int, error: str, address: str) -> None:
    with session_scope() as s:
        m = s.get(Machine, machine_id)
        if m is None:
            return
        m.last_error = error[:1000]
        if not error:
            m.last_ok_at = func.now()
            if address and (m.addresses or [])[:1] != [address]:   # the address that worked goes first
                m.addresses = [address, *[a for a in m.addresses or [] if a != address]]


async def check(machine_id: int, hub: Hub) -> dict[str, Any]:
    with session_scope() as s:
        m = s.get(Machine, machine_id)
        if m is None:
            raise DomainError("machine not found", status=404, code="not_found")
        machine = _machine_dict(m)
    if machine["connection"] == "agent":
        ok = hub.link(machine_id).online()
        await asyncio.to_thread(_mark, machine_id, "" if ok else "小代理不在线", "")
        return {"ok": ok, "detail": "小代理在线" if ok else "小代理不在线（超过 45 秒没连回平台）"}
    try:
        conn, addr = await ssh_connect(machine)
    except DomainError as exc:
        return {"ok": False, "detail": exc.message}
    try:
        result = await asyncio.wait_for(conn.run("echo aiops-ok", check=False), 15)
        out = str(result.stdout or "").strip()
    except Exception as exc:  # noqa: BLE001
        out = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()
    ok = "aiops-ok" in out
    return {"ok": ok, "detail": f"经 {addr} 登录成功" if ok else f"登录了，但测试命令没有输出：{out[:200]}"}


# --------------------------------------------------------------------------- the hub


class Hub:
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.lives: dict[int, Live] = {}
        self.links: dict[int, AgentLink] = {}
        self.ticker: asyncio.Task[None] | None = None
        self.bs_ticker: asyncio.Task[None] | None = None

    # ---- lifecycle
    async def start(self) -> None:
        # One hub per process, but the app can start twice in one process: the machine-agent test runs the
        # TestClient's app and a real uvicorn server. Two tickers then drive the same sessions at once and Postgres
        # deadlocks on their conversation rows (CI run 49133821000). The newest start owns the tickers.
        for task in (self.ticker, self.bs_ticker):
            _cancel(task)
        self.loop = asyncio.get_running_loop()
        self.lives.clear()
        self.links.clear()
        await asyncio.to_thread(self._close_leftovers)
        self.ticker = asyncio.create_task(self._tick_forever())
        self.bs_ticker = asyncio.create_task(self._brainstorm_forever())

    async def stop(self) -> None:
        for task in (self.ticker, self.bs_ticker):
            _cancel(task)
        for live in list(self.lives.values()):
            with contextlib.suppress(Exception):
                await live.backend.close()
        self.lives.clear()

    @staticmethod
    def _close_leftovers() -> None:
        with session_scope() as s:
            terminal_svc.close_all_open(s, "平台重启了，原来的连接已断开（可以重新打开终端）")

    def link(self, machine_id: int) -> AgentLink:
        link = self.links.get(machine_id)
        if link is None:
            link = self.links[machine_id] = AgentLink(machine_id)
        return link

    def online(self, machine_id: int) -> bool:
        link = self.links.get(machine_id)
        return link is not None and link.online()

    # ---- sessions
    async def open(self, machine_id: int, cols: int, rows: int) -> int:
        def create() -> tuple[int, dict[str, Any]]:
            with session_scope() as s:
                m = s.get(Machine, machine_id)
                if m is None:
                    raise DomainError("machine not found", status=404, code="not_found")
                row = terminal_svc.create(s, m, cols=cols, rows=rows)
                return row.id, _machine_dict(m)

        sid, machine = await asyncio.to_thread(create)
        live = Live(sid=sid, machine_id=machine_id, connection=machine["connection"])
        live.backend = (AgentBackend(self, sid, machine_id) if machine["connection"] == "agent"
                        else SshBackend(self, sid))
        self.lives[sid] = live
        try:
            await live.backend.open(machine, cols, rows)
        except Exception as exc:
            self.lives.pop(sid, None)
            why = exc.message if isinstance(exc, DomainError) else f"{type(exc).__name__}: {exc}"
            await asyncio.to_thread(self._close_row, sid, f"没连上：{why}"[:500])
            raise
        return sid

    @staticmethod
    def _close_row(sid: int, reason: str) -> None:
        with session_scope() as s:
            row = s.get(TerminalSession, sid)
            if row is not None:
                terminal_svc.close(s, row, reason)

    def on_output(self, sid: int, text: str) -> None:
        live = self.lives.get(sid)
        if live is None or not text:
            return
        live.ring = (live.ring + text)[-RING_CHARS:]
        live.pending.append(text)
        live.last_output = time.time()
        live.total += len(text)
        for q in list(live.subscribers):
            q.put_nowait({"t": "o", "d": text})

    def on_closed(self, sid: int, reason: str) -> None:
        live = self.lives.get(sid)
        if live is None or live.closing:
            return
        if self.loop is not None:
            self.loop.create_task(self.close(sid, reason))

    async def close(self, sid: int, reason: str) -> None:
        live = self.lives.get(sid)
        if live is not None:
            live.closing = True
            with contextlib.suppress(Exception):
                await live.backend.close()
            await asyncio.to_thread(self._flush_and_drive, live, False)
            self.lives.pop(sid, None)
            for q in list(live.subscribers):
                q.put_nowait({"t": "closed", "reason": reason})
        await asyncio.to_thread(self._close_row, sid, reason)

    async def type(self, sid: int, data: str) -> None:
        """Keystrokes from the owner's browser (only while the owner has control)."""
        live = self.lives.get(sid)
        if live is not None and not live.closing and live.controller == "owner":
            await live.backend.write(data)

    async def resize(self, sid: int, cols: int, rows: int) -> None:
        live = self.lives.get(sid)
        if live is not None and 10 <= cols <= 500 and 4 <= rows <= 200:
            await live.backend.resize(cols, rows)

    def set_controller(self, sid: int, controller: str) -> None:
        live = self.lives.get(sid)
        if live is not None:
            live.controller = controller
            self.poke(sid)

    def poke(self, sid: int) -> None:
        live = self.lives.get(sid)
        if live is not None:
            for q in list(live.subscribers):
                q.put_nowait({"t": "s"})

    def subscribe(self, sid: int) -> tuple[asyncio.Queue[dict[str, Any]], str] | None:
        """A queue of live output plus what the screen showed so far (taken together, so nothing is lost)."""
        live = self.lives.get(sid)
        if live is None:
            return None
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        live.subscribers.add(q)
        return q, live.ring

    def viewers(self) -> dict[int, int]:
        """Open pages per terminal (ADR-206: a rebuild would cut them off)."""
        return {sid: len(live.subscribers) for sid, live in self.lives.items() if live.subscribers}

    def unsubscribe(self, sid: int, q: asyncio.Queue[dict[str, Any]]) -> None:
        live = self.lives.get(sid)
        if live is not None:
            live.subscribers.discard(q)

    # ---- the machine agent
    async def agent_poll(self, machine_id: int, wait: float) -> list[dict[str, Any]]:
        link = self.link(machine_id)
        link.last_seen = time.time()
        link.polling += 1
        try:
            items: list[dict[str, Any]] = []
            if link.outbox.empty():
                with contextlib.suppress(TimeoutError):
                    items.append(await asyncio.wait_for(link.outbox.get(), timeout=wait))
            while not link.outbox.empty():
                items.append(link.outbox.get_nowait())
            return items
        finally:
            link.polling -= 1
            link.last_seen = time.time()

    async def agent_hello(self, machine_id: int) -> None:
        """The agent (re)started: its shells are gone, so are the sessions that used them."""
        self.link(machine_id).last_seen = time.time()
        for sid, live in list(self.lives.items()):
            if live.machine_id == machine_id:
                await self.close(sid, "机器上的小代理重启了，原来的终端已断开")

    def agent_events(self, machine_id: int, events: list[dict[str, Any]]) -> list[int]:
        """Output and closed shells from the agent. Returns the sessions it should drop (no longer open here)."""
        self.link(machine_id).last_seen = time.time()
        unknown: list[int] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            try:
                sid = int(ev.get("sid") or 0)
            except (TypeError, ValueError):
                continue
            live = self.lives.get(sid)
            if live is None or live.machine_id != machine_id:
                unknown.append(sid)
                continue   # never another machine's session
            if ev.get("out"):
                self.on_output(sid, str(ev["out"]))
            if ev.get("closed") is not None:
                self.on_closed(sid, str(ev.get("closed") or "shell 已退出")[:300])
        return sorted(set(unknown))

    # ---- the tick: store output, drive the agent
    def _flush_and_drive(self, live: Live, drive: bool = True) -> list[str]:
        chunks, live.pending = live.pending, []
        with session_scope() as s:
            if chunks:
                terminal_svc.append_output(s, live.sid, "".join(chunks))
            writes = terminal_svc.advance(s, live.sid, last_output_at=live.last_output,
                                          output_chars=live.total) if drive else []
            row = s.get(TerminalSession, live.sid)
            if row is not None:
                live.controller = row.controller
                last = s.execute(select(func.max(ConversationMessage.updated_at), func.count())
                                 .where(ConversationMessage.conversation_id == row.conversation_id)).one()
                fp = f"{row.controller}|{row.status}|{row.agent}|{last[0]}|{last[1]}"
                if fp != live.fingerprint:
                    live.fingerprint = fp
                    for q in list(live.subscribers):
                        q.put_nowait({"t": "s"})
        return writes

    async def _tick_forever(self) -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            for live in list(self.lives.values()):
                if live.closing:
                    continue
                try:
                    writes = await asyncio.to_thread(self._flush_and_drive, live)
                    for command in writes:
                        await live.backend.write(command + "\r")
                except Exception:  # noqa: BLE001 - one session's trouble must not stop the others
                    log.exception("terminal %s tick failed", live.sid)


    # ---- ADR-203: brainstorm agents working on the machines
    async def drive_brainstorms(self) -> None:
        """Open a terminal for each machine job a brainstorm turn asked for, then follow the jobs."""
        from app.services import brainstorm_machines as bm

        def todo() -> list[tuple[int, int, int, int | None]]:
            with session_scope() as s:
                return bm.to_open(s)

        for msg_id, index, machine_id, reuse in await asyncio.to_thread(todo):
            sid = reuse if reuse is not None and reuse in self.lives and not self.lives[reuse].closing else None
            error = ""
            if sid is None:
                try:
                    sid = await self.open(machine_id, 120, 32)
                except Exception as exc:  # noqa: BLE001 - the turn goes on without this machine
                    error = f"没连上：{exc.message if isinstance(exc, DomainError) else f'{type(exc).__name__}: {exc}'}"

            def attach(m: int = msg_id, i: int = index, t: int | None = sid, e: str = error) -> int | None:
                with session_scope() as s:
                    return bm.attach(s, m, i, t, e)

            started = await asyncio.to_thread(attach)
            if started is not None:
                self.set_controller(started, "agent")

        def follow() -> None:
            with session_scope() as s:
                bm.check(s)

        await asyncio.to_thread(follow)

    # ---- ADR-204: tasks running their code on the machines
    async def drive_tasks(self) -> None:
        """Open a terminal for each task job that is ready (code fetched first), then follow the jobs."""
        from app.services import task_machines as tm

        def todo() -> list[tuple[int, int, int]]:
            from app.services import drain

            with session_scope() as s:
                if drain.active(s):   # ADR-206: no new machine stage while waiting to rebuild
                    return []
                return tm.to_open(s)

        for task_id, index, machine_id in await asyncio.to_thread(todo):
            sid: int | None = None
            error = ""
            try:
                sid = await self.open(machine_id, 140, 36)
            except Exception as exc:  # noqa: BLE001 - the job records why; the others go on
                error = f"没连上：{exc.message if isinstance(exc, DomainError) else f'{type(exc).__name__}: {exc}'}"

            def attach(t: int = task_id, i: int = index, x: int | None = sid, e: str = error) -> int | None:
                with session_scope() as s:
                    return tm.attach(s, t, i, x, e)

            started = await asyncio.to_thread(attach)
            if started is not None:
                self.set_controller(started, "agent")
            elif sid is not None:   # the job did not take the terminal (task paused meanwhile, booked): close it
                await self.close(sid, "任务这一步没有开始，终端已关闭")

        def follow() -> list[int]:
            with session_scope() as s:
                tm.check(s)
                return list(s.info.get("aiops_close_terminals") or [])

        for sid in await asyncio.to_thread(follow):
            await self.close(sid, "任务在这台机器上的这一步做完了，终端已关闭（记录保留在这里和任务的运行报告里）")

    @staticmethod
    def _machine_work() -> tuple[bool, bool]:
        """(a discussion, a task) waits for a machine or works on one. One question instead of the four rounds
        below, each with its own transaction: most of the time there is nothing."""
        from app.services import brainstorm_machines as bm
        from app.services import task_machines as tm

        with session_scope() as s:
            row = s.execute(select(exists().where(bm.is_waiting()), exists().where(tm.is_active()))).one()
            return bool(row[0]), bool(row[1])

    async def drive_machines(self) -> None:
        discussions, tasks = await asyncio.to_thread(self._machine_work)
        if discussions:
            try:
                await self.drive_brainstorms()
            except Exception:  # noqa: BLE001 - try again next time
                log.exception("brainstorm machine work tick failed")
        if tasks:
            try:
                await self.drive_tasks()
            except Exception:  # noqa: BLE001 - try again next time
                log.exception("task machine work tick failed")

    async def _brainstorm_forever(self) -> None:
        while True:
            await idle.watch.nap(BRAINSTORM_TICK_SECONDS, "pages")   # ADR-254
            try:
                await self.drive_machines()
            except Exception:  # noqa: BLE001 - the database restarts: try again next time
                log.exception("looking for machine work failed")


def _cancel(task: asyncio.Task[None] | None) -> None:
    """Cancel a ticker from any thread: it may belong to another event loop (see Hub.start)."""
    if task is None or task.done():
        return
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        here = None
    loop = task.get_loop()
    if loop is here:
        task.cancel()
    else:
        with contextlib.suppress(RuntimeError):   # that loop is already closed: its tasks no longer run
            loop.call_soon_threadsafe(task.cancel)


hub = Hub()
