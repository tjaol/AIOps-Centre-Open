"""Version 85: HF 中转 (ADR-211). A machine downloads from Hugging Face through the platform's PC.

Against a real in-process SSH server that allows remote port forwards: the switch opens 127.0.0.1:<port> on the
machine, a CONNECT to huggingface.co there comes out of the platform (here: at a local echo server), other hosts
and plain HTTP are refused with a reason, the helper script lands on the machine, the switch survives joining
again, turning it off closes the port, and a dropped connection comes back by itself.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.config import get_settings
from app.services import hf_relay
from app.services import machines as machine_svc

API = "/api/v1"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ForwardingSshd:
    """asyncssh server on 127.0.0.1 that allows remote forwards (like a stock OpenSSH sshd) and runs commands
    with /bin/sh in a fake HOME, so the helper script really gets written."""

    def __init__(self, authorized: str, home: Path) -> None:
        import asyncssh

        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.home = home
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.authorized = authorized
        self.conns: list = []
        threading.Thread(target=self._run, daemon=True).start()
        assert self.ready.wait(10)

    async def _process(self, process) -> None:
        if process.command:
            out = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", process.command], capture_output=True,
                                          text=True, env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"})
            process.stdout.write(out.stdout)
            process.exit(out.returncode)
            return
        process.exit(0)

    def _run(self) -> None:
        import asyncssh

        outer = self

        class Server(asyncssh.SSHServer):
            def connection_made(self, conn):
                outer.conns.append(conn)

            def server_requested(self, listen_host, listen_port):
                return listen_host in ("127.0.0.1", "localhost")

        asyncio.set_event_loop(self.loop)

        async def start():
            return await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[self.host_key],
                authorized_client_keys=asyncssh.import_authorized_keys(self.authorized),
                process_factory=self._process)

        self.server = self.loop.run_until_complete(start())
        self.port = self.server.sockets[0].getsockname()[1]
        self.ready.set()
        self.loop.run_forever()

    def drop_all(self) -> None:
        for c in list(self.conns):
            self.loop.call_soon_threadsafe(c.abort)
        self.conns.clear()

    def stop(self) -> None:
        self.drop_all()
        self.loop.call_soon_threadsafe(self.server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)


class EchoServer:
    """Stands in for huggingface.co:443: echoes bytes back."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._echo, args=(c,), daemon=True).start()

    @staticmethod
    def _echo(c: socket.socket) -> None:
        with c:
            while data := c.recv(65536):
                c.sendall(data)


@pytest.fixture
def relay_env(monkeypatch, tmp_path):
    pytest.importorskip("asyncssh")
    port = _free_port()
    monkeypatch.setattr(get_settings(), "hf_relay_port", port)
    echo = EchoServer()
    dialled: list[str] = []

    async def dial(host: str):
        dialled.append(host)
        return await asyncio.open_connection("127.0.0.1", echo.port)

    monkeypatch.setattr(hf_relay, "_dial", dial)
    monkeypatch.setattr(hf_relay, "BACKOFF_FIRST", 0.3)
    home = tmp_path / "home"
    home.mkdir()
    sshd = ForwardingSshd(machine_svc.public_key() + "\n", home)
    yield {"port": port, "sshd": sshd, "home": home, "dialled": dialled}
    sshd.stop()
    echo.sock.close()


def _machine(client, sshd, name="3090"):
    c = client.post(f"{API}/machines/enroll-codes", json={"os": "linux", "connection": "ssh", "name": name,
                                                           "base_url": "https://pc.tail1234.ts.net"}).json()
    body = {"code": c["code"], "hostname": "gpu-server", "username": "alex", "tailscale_ip": "127.0.0.1",
            "tailscale_dns": "", "port": sshd.port, "gpu": "NVIDIA GeForce RTX 3090",
            "host_key": sshd.host_key.export_public_key().decode().strip()}
    r = client.post(f"{API}/machine-setup/enroll", json=body, headers={"Authorization": ""})
    assert r.status_code == 200, r.text
    return r.json()["machine_id"]


def _wait_state(client, mid, state, timeout=15.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        m = next(x for x in client.get(f"{API}/machines").json() if x["id"] == mid)
        last = m["hf_relay"]
        if last and last["state"] == state:
            return last
        time.sleep(0.1)
    raise AssertionError(f"relay never reached {state}: {last}")


def _connect(port: int, target: str) -> tuple[socket.socket, bytes]:
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = s.recv(4096)
        if not chunk:
            break
        head += chunk
    return s, head


# --------------------------------------------------------------------------- pieces


def test_only_the_hugging_face_domains_pass():
    domains = hf_relay.allowed_domains()
    for ok in ("huggingface.co", "cdn-lfs.huggingface.co", "hf.co", "cas-bridge.xethub.hf.co", "HF.CO."):
        assert hf_relay.host_allowed(ok, domains), ok
    for no in ("evil.com", "huggingface.co.evil.com", "nothf.co", "127.0.0.1", "github.com", ""):
        assert not hf_relay.host_allowed(no, domains), no


def test_helper_script_parses_and_carries_the_port(tmp_path):
    files = hf_relay.helper_files()
    port = str(get_settings().hf_relay_port)
    for name, text in files.items():
        assert f"127.0.0.1:{port}" in text, name
        p = tmp_path / name.replace("/", "_")
        p.write_text(text)
        assert subprocess.run(["sh", "-n", str(p)]).returncode == 0, name
    # without arguments it prints its usage instead of doing nothing silently
    p = tmp_path / "bin_hf-via-pc"
    out = subprocess.run(["sh", str(p)], capture_output=True, text=True)
    assert out.returncode == 2 and "hf download" in out.stdout


# --------------------------------------------------------------------------- end to end over a real SSH server


def test_relay_forwards_hugging_face_and_refuses_the_rest(client, relay_env):
    mid = _machine(client, relay_env["sshd"])
    assert next(x for x in client.get(f"{API}/machines").json() if x["id"] == mid)["hf_relay"] is None   # off
    r = client.post(f"{API}/machines/{mid}/hf-relay", json={"enabled": True})
    assert r.status_code == 200, r.text
    view = _wait_state(client, mid, "on")
    assert view["port"] == relay_env["port"] and "hf-via-pc" in view["detail"]

    # on the machine: 127.0.0.1:<port> is a proxy that reaches huggingface.co through the platform
    s, head = _connect(relay_env["port"], "huggingface.co:443")
    assert head.startswith(b"HTTP/1.1 200"), head
    s.sendall(b"hello through the PC")
    assert s.recv(100) == b"hello through the PC"
    s.close()
    assert relay_env["dialled"] == ["huggingface.co"]

    s, head = _connect(relay_env["port"], "evil.com:443")
    assert head.startswith(b"HTTP/1.1 403") and "不在里面".encode() in head + s.recv(4096)
    s.close()
    s, head = _connect(relay_env["port"], "huggingface.co:22")
    assert head.startswith(b"HTTP/1.1 403")
    s.close()
    s = socket.create_connection(("127.0.0.1", relay_env["port"]), timeout=10)
    s.sendall(b"GET http://huggingface.co/ HTTP/1.1\r\nHost: huggingface.co\r\n\r\n")
    assert s.recv(4096).startswith(b"HTTP/1.1 405")
    s.close()
    assert relay_env["dialled"] == ["huggingface.co"]   # nothing refused ever left the PC

    view = _wait_state(client, mid, "on")
    assert view["connections"] == 1 and view["refused"] == 3 and view["bytes_down"] >= 20
    assert view["last_refused"] == "huggingface.co:22"

    # the helper landed on the machine
    helper = relay_env["home"] / "aiops" / "bin" / "hf-via-pc"
    assert helper.exists() and f"127.0.0.1:{relay_env['port']}" in helper.read_text()
    assert (relay_env["home"] / "aiops" / "hf-via-pc.env").exists()

    # off: the port on the machine closes
    r = client.post(f"{API}/machines/{mid}/hf-relay", json={"enabled": False})
    assert r.status_code == 200 and r.json()["hf_relay"] is None
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", relay_env["port"]), timeout=1).close()
        except OSError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError("the relay port is still open after switching it off")


def test_relay_comes_back_after_the_connection_drops(client, relay_env):
    mid = _machine(client, relay_env["sshd"])
    client.post(f"{API}/machines/{mid}/hf-relay", json={"enabled": True})
    _wait_state(client, mid, "on")
    relay_env["sshd"].drop_all()
    view = _wait_state(client, mid, "retrying")
    assert "重连" in view["detail"]
    _wait_state(client, mid, "on")
    s, head = _connect(relay_env["port"], "hf.co:443")
    assert head.startswith(b"HTTP/1.1 200")
    s.close()


def test_switch_survives_joining_again_and_is_ssh_linux_only(client, relay_env):
    mid = _machine(client, relay_env["sshd"])
    client.post(f"{API}/machines/{mid}/hf-relay", json={"enabled": True})
    _wait_state(client, mid, "on")
    assert _machine(client, relay_env["sshd"]) == mid   # same name: joined again
    m = next(x for x in client.get(f"{API}/machines").json() if x["id"] == mid)
    assert m["info"].get("hf_relay") is True and m["hf_relay"] is not None

    c = client.post(f"{API}/machines/enroll-codes", json={"os": "macos", "connection": "agent", "name": "mac",
                                                           "base_url": "https://pc.tail1234.ts.net"}).json()
    r = client.post(f"{API}/machine-setup/enroll", headers={"Authorization": ""},
                    json={"code": c["code"], "hostname": "mac", "username": "alex", "tailscale_ip": "100.1.2.3"})
    assert r.status_code == 200, r.text
    r = client.post(f"{API}/machines/{r.json()['machine_id']}/hf-relay", json={"enabled": True})
    assert r.status_code == 422 and r.json()["code"] == "hf_relay_unsupported"


def test_relays_restart_from_the_database_and_start_twice_keeps_one(client, relay_env):
    mid = _machine(client, relay_env["sshd"])
    client.post(f"{API}/machines/{mid}/hf-relay", json={"enabled": True})
    _wait_state(client, mid, "on")
    first = hf_relay.relays.relays[mid]
    client.portal.call(hf_relay.relays.start)   # what the api does on start-up (twice in one process here)
    _wait_state(client, mid, "on")
    assert hf_relay.relays.relays[mid] is not first and first.task.done()
    assert list(hf_relay.relays.relays) == [mid]
