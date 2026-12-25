"""HF 中转 (ADR-211): a machine downloads from Hugging Face through the owner's PC.

The 3090 sits on a network where huggingface.co is slow or blocked; the owner's PC (where the platform runs) is
not. The platform already reaches the machine over SSH through Tailscale, so for a machine with the relay on, the
api process keeps one SSH connection open and asks the machine's sshd for a *remote* port forward:

  machine 127.0.0.1:<HF_RELAY_PORT>  --ssh over Tailscale-->  api process  -->  small CONNECT proxy  -->  internet

* Nothing is installed or opened on the PC, and nothing is reachable from the tailnet: the listening port is on the
  machine's loopback (sshd binds remote forwards to localhost unless GatewayPorts says otherwise), and the proxy in
  the api process listens on 127.0.0.1 with a random port.
* The proxy only does HTTPS CONNECT to port 443 of the allowed domains (HF_RELAY_HOSTS: huggingface.co, hf.co and
  their subdomains, which cover the LFS CDN and the Xet storage). Anything else gets 403 with a reason, so the
  shared machine's other users cannot use the owner's line as a general proxy and its other traffic never changes.
* On the machine the platform writes ~/aiops/bin/hf-via-pc (run one command with the proxy set) and
  ~/aiops/hf-via-pc.env (source it). Nothing else on the machine is touched: no shell profile, no system proxy.
* When the connection drops (machine rebooted, Tailscale blip, api restart) it comes back by itself: waits 5 s,
  doubling to 5 minutes while it keeps failing, back to 5 s after a connection that lived a minute.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings
from app.db import session_scope
from app.models import Machine
from app.services.errors import DomainError

log = logging.getLogger(__name__)

HEADER_LIMIT = 8192
HEADER_TIMEOUT = 30.0
UPSTREAM_TIMEOUT = 20.0
CHUNK = 65536
BACKOFF_FIRST = 5.0
BACKOFF_MAX = 300.0
STABLE_SECONDS = 60.0

HELPER = r"""#!/bin/sh
# AI Ops Centre「HF 中转」(ADR-211)：让一条命令经主人电脑下载 Hugging Face。
#   hf-via-pc hf download Qwen/Qwen3-VL-8B-Instruct
#   hf-via-pc conda run -n myenv --no-capture-output hf download <模型>
#   hf-via-pc --check          看中转通不通
# 只放行 huggingface.co / hf.co（平台的 HF_RELAY_HOSTS），别的网站会被拒绝，所以只用它跑下载命令。
# 中转由平台「算力」页的「HF 中转」开关维持；平台没在运行或开关关着时这里连不上。
P=http://127.0.0.1:__PORT__
export HTTPS_PROXY=$P https_proxy=$P HTTP_PROXY=$P http_proxy=$P ALL_PROXY= all_proxy=
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
unset HF_ENDPOINT
if [ "${1:-}" = "--check" ]; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 https://huggingface.co/api/models?limit=1) || code=000
  if [ "$code" = 200 ]; then echo "HF 中转可用（经主人电脑）"; exit 0; fi
  echo "HF 中转不通（HTTP $code）：到平台「算力」页看这台机器的「HF 中转」状态"; exit 1
fi
[ $# -gt 0 ] || { sed -n '2,7p' "$0"; exit 2; }
exec "$@"
"""

ENV_FILE = """# AI Ops Centre「HF 中转」(ADR-211)：source ~/aiops/hf-via-pc.env 后，这个 shell 里的下载都经主人电脑。
# 只放行 huggingface.co / hf.co；别的网站会被拒绝，用完开一个新 shell（或 unset HTTPS_PROXY https_proxy）。
export HTTPS_PROXY=http://127.0.0.1:__PORT__ https_proxy=http://127.0.0.1:__PORT__
export NO_PROXY=localhost,127.0.0.1,::1 no_proxy=localhost,127.0.0.1,::1
unset HF_ENDPOINT
"""


async def _dial(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """The upstream connection (tests point this at a local server)."""
    return await asyncio.open_connection(host, 443)


def port() -> int:
    return int(get_settings().hf_relay_port)


def allowed_domains() -> list[str]:
    from app.services.runtime_settings import parse_domains

    try:
        return parse_domains(get_settings().hf_relay_hosts)
    except ValueError:
        log.warning("HF_RELAY_HOSTS is not a list of domains; using the Hugging Face defaults")
        return ["huggingface.co", "*.huggingface.co", "hf.co", "*.hf.co"]


def host_allowed(host: str, domains: list[str]) -> bool:
    h = host.strip().lower().rstrip(".")
    for d in domains:
        if d.startswith("*."):
            if h.endswith(d[1:]):
                return True
        elif h == d:
            return True
    return False


def helper_files() -> dict[str, str]:
    p = str(port())
    return {"bin/hf-via-pc": HELPER.replace("__PORT__", p), "hf-via-pc.env": ENV_FILE.replace("__PORT__", p)}


# --------------------------------------------------------------------------- the proxy (api side)


@dataclass
class Stats:
    connections: int = 0
    refused: int = 0
    bytes_down: int = 0
    bytes_up: int = 0
    last_host: str = ""
    last_refused: str = ""


async def _reply(writer: asyncio.StreamWriter, status: str, why: str = "") -> None:
    body = why.encode()
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                 f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
    with contextlib.suppress(Exception):
        await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: Any) -> None:
    try:
        while True:
            data = await reader.read(CHUNK)
            if not data:
                break
            count(len(data))
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, stats: Stats,
                 domains: list[str]) -> None:
    """One client of the proxy: `CONNECT host:443 HTTP/1.1`, then bytes both ways."""
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            return
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = line.split()
        if len(parts) != 3 or parts[0].upper() != "CONNECT":
            stats.refused += 1
            await _reply(writer, "405 Method Not Allowed",
                         "HF 中转只转发 HTTPS（CONNECT）。用 https:// 地址下载。\n")
            return
        target = parts[1]
        host, _, port_s = target.rpartition(":")
        host = host.strip("[]")
        if not host or port_s != "443":
            stats.refused += 1
            stats.last_refused = target[:200]
            await _reply(writer, "403 Forbidden", f"HF 中转只允许 443 端口：{target}\n")
            return
        if not host_allowed(host, domains):
            stats.refused += 1
            stats.last_refused = host[:200]
            await _reply(writer, "403 Forbidden",
                         f"HF 中转只放行 {', '.join(domains)}，{host} 不在里面（平台 .env 的 HF_RELAY_HOSTS）。\n")
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(_dial(host), UPSTREAM_TIMEOUT)
            upstream_writer = up_writer
        except (OSError, TimeoutError) as exc:
            await _reply(writer, "502 Bad Gateway", f"主人电脑连不上 {host}：{type(exc).__name__} {exc}\n")
            return
        stats.connections += 1
        stats.last_host = host[:200]
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()

        def down(n: int) -> None:
            stats.bytes_down += n

        def up(n: int) -> None:
            stats.bytes_up += n

        await asyncio.gather(_pipe(up_reader, writer, down), _pipe(reader, up_writer, up))
    except Exception:  # noqa: BLE001 - one bad client must never stop the proxy
        log.exception("HF relay: a client failed")
    finally:
        for w in (writer, upstream_writer):
            if w is not None:
                with contextlib.suppress(Exception):
                    w.close()


# --------------------------------------------------------------------------- the relay per machine


@dataclass
class Relay:
    machine_id: int
    state: str = "connecting"   # connecting / on / retrying / failed
    detail: str = ""
    since: float = field(default_factory=time.time)
    address: str = ""
    stats: Stats = field(default_factory=Stats)
    task: asyncio.Task[None] | None = None
    server: asyncio.Server | None = None

    def view(self) -> dict[str, Any]:
        s = self.stats
        return {"enabled": True, "state": self.state, "detail": self.detail, "since": self.since,
                "address": self.address, "port": port(), "connections": s.connections, "refused": s.refused,
                "bytes_down": s.bytes_down, "bytes_up": s.bytes_up, "last_host": s.last_host,
                "last_refused": s.last_refused}


def _enabled_ssh_machines() -> list[int]:
    with session_scope() as s:
        from sqlalchemy import select

        rows = s.scalars(select(Machine).where(Machine.connection == "ssh")).all()
        return [m.id for m in rows if (m.info or {}).get("hf_relay")]


def _machine(machine_id: int) -> dict[str, Any] | None:
    from app.services.terminal_hub import _machine_dict

    with session_scope() as s:
        m = s.get(Machine, machine_id)
        return _machine_dict(m) if m is not None else None


def _why(exc: BaseException) -> str:
    import asyncssh

    if isinstance(exc, DomainError):
        return exc.message
    if isinstance(exc, asyncssh.ChannelListenError):
        return (f"那台机器不让平台在 127.0.0.1:{port()} 上开端口：端口被占用，或 sshd 设了 AllowTcpForwarding no"
                f"（{exc}）。换端口：平台 .env 里 HF_RELAY_PORT=别的数字，重启 api")
    return f"{type(exc).__name__}: {exc}"[:300]


class Relays:
    """All relays of the api process (there is one, ADR-003). `start()` twice in one process keeps one set."""

    def __init__(self) -> None:
        self.relays: dict[int, Relay] = {}

    async def start(self) -> None:
        await self.stop()
        for machine_id in await asyncio.to_thread(_enabled_ssh_machines):
            self.enable(machine_id)

    async def stop(self) -> None:
        for machine_id in list(self.relays):
            await self.disable(machine_id)

    def status(self, machine_id: int, enabled: bool) -> dict[str, Any] | None:
        relay = self.relays.get(machine_id)
        if relay is not None:
            return relay.view()
        if enabled:   # on in the database, but not running in this process (yet)
            return {"enabled": True, "state": "connecting", "detail": "", "port": port()}
        return None

    def enable(self, machine_id: int) -> Relay:
        relay = self.relays.get(machine_id)
        if relay is None or relay.task is None or relay.task.done():
            relay = self.relays[machine_id] = Relay(machine_id)
            relay.task = asyncio.create_task(self._run(relay))
        return relay

    async def disable(self, machine_id: int) -> None:
        relay = self.relays.pop(machine_id, None)
        if relay is None:
            return
        if relay.task is not None:
            relay.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await relay.task
        if relay.server is not None:
            relay.server.close()

    async def _proxy(self, relay: Relay) -> int:
        if relay.server is None:
            domains = allowed_domains()
            relay.server = await asyncio.start_server(
                lambda r, w: handle(r, w, relay.stats, domains), "127.0.0.1", 0, limit=HEADER_LIMIT)
        return int(relay.server.sockets[0].getsockname()[1])

    async def _run(self, relay: Relay) -> None:
        from app.services.terminal_hub import ssh_connect

        wait = BACKOFF_FIRST
        while True:
            started = time.time()
            conn = None
            try:
                machine = await asyncio.to_thread(_machine, relay.machine_id)
                if machine is None:
                    relay.state, relay.detail = "failed", "机器已从平台删除"
                    return
                if machine["connection"] != "ssh" or machine.get("os") == "windows":
                    relay.state, relay.detail = "failed", "HF 中转只支持 SSH 接入的 Linux / Mac 机器"
                    return
                local = await self._proxy(relay)
                conn, relay.address = await ssh_connect(machine)
                listener = await asyncio.wait_for(
                    conn.forward_remote_port("127.0.0.1", port(), "127.0.0.1", local), UPSTREAM_TIMEOUT)
                await self._install_helper(conn)
                relay.state, relay.since = "on", time.time()
                relay.detail = f"经 {relay.address}；那台机器上用 hf-via-pc <命令>（127.0.0.1:{port()}）"
                await conn.wait_closed()
                listener.close()
                raise ConnectionError("SSH 连接断了")
            except asyncio.CancelledError:
                if conn is not None:
                    conn.close()
                raise
            except Exception as exc:  # noqa: BLE001 - keep retrying, say why on the page
                if conn is not None:
                    conn.close()
                if time.time() - started >= STABLE_SECONDS:
                    wait = BACKOFF_FIRST
                relay.state, relay.since = "retrying", time.time()
                relay.detail = f"{_why(exc)}；{int(wait)} 秒后重连"
                log.info("HF relay for machine %s: %s", relay.machine_id, relay.detail)
            await asyncio.sleep(wait)
            wait = min(wait * 2, BACKOFF_MAX)

    @staticmethod
    async def _install_helper(conn: Any) -> None:
        """~/aiops/bin/hf-via-pc and ~/aiops/hf-via-pc.env, rewritten on every connection (the port may change)."""
        files = helper_files()
        script = ("set -e; mkdir -p ~/aiops/bin; "
                  "cat > ~/aiops/bin/hf-via-pc.new <<'AIOPS_HF_EOF'\n" + files["bin/hf-via-pc"] + "AIOPS_HF_EOF\n"
                  "chmod 755 ~/aiops/bin/hf-via-pc.new; mv ~/aiops/bin/hf-via-pc.new ~/aiops/bin/hf-via-pc; "
                  "cat > ~/aiops/hf-via-pc.env <<'AIOPS_HF_EOF'\n" + files["hf-via-pc.env"] + "AIOPS_HF_EOF\n")
        try:
            await asyncio.wait_for(conn.run(script, check=False), 20)
        except Exception:  # noqa: BLE001 - the relay works without the helper; the page shows the env lines too
            log.warning("HF relay: writing hf-via-pc on the machine failed", exc_info=True)


relays = Relays()
