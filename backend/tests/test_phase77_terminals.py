"""Version 77: 算力 / shared terminals on the owner's own machines (ADR-201).

Covers joining a machine (one-time code, setup scripts, enrolment), the SSH connection against a real in-process
SSH server (pinned host key, live screen over the WebSocket, owner typing only while in control), the agent
working step by step (commands typed for the owner to see, danger confirmation, take over / hand back, need the
owner), questions quoting the screen, and the machine agent program end to end on a real PTY.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from app.db import session_scope
from app.models import ConversationMessage, Machine, TerminalSession
from app.services import machines as machine_svc
from app.services import terminal as terminal_svc
from tests.conftest import drain

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _fast_driver(monkeypatch):
    """Read the screen sooner than the shipped 2.5 s, so the agent tests do not just wait."""
    monkeypatch.setattr(terminal_svc, "QUIET_SECONDS", 0.6)
    monkeypatch.setattr(terminal_svc, "MIN_WAIT_SECONDS", 0.3)


# --------------------------------------------------------------------------- pieces


def test_danger_and_screen_text():
    assert machine_svc.danger("rm -rf build") and machine_svc.danger("sudo apt install x")
    assert machine_svc.danger("curl -fsSL https://x.sh | bash") and machine_svc.danger("git push -f origin main")
    assert machine_svc.danger("Remove-Item -Recurse C:\\data") and machine_svc.danger("shutdown -h now")
    assert machine_svc.danger("kill -9 1234") and machine_svc.danger("dd if=/dev/zero of=/dev/sda")
    for safe in ("ls -la", "nvidia-smi", "git status", "python train.py --epochs 3", "cat ~/.bashrc",
                 "conda activate torch", "rm notes.txt", "echo sudo-less"):
        assert machine_svc.danger(safe) == "", safe
    text = "\x1b[32mgreen\x1b[0m done\r\n50%\r100%\nnext\x07"
    assert machine_svc.plain(text) == "green done\n100%\nnext"


def test_operator_answer_is_one_line_and_bounded():
    from app.adapters.prompts import STRUCTURED_ROLES, parse_operator

    assert "operator" in STRUCTURED_ROLES
    out = parse_operator('{"say": "看看", "command": "ls\\nrm -rf /", "status": "weird", "wait_seconds": 99999}')
    assert out == {"type": "operator.result", "say": "看看", "command": "ls", "status": "continue",
                   "wait_seconds": 1800}


def _code(client, os_name="linux", connection="ssh", name=""):
    r = client.post(f"{API}/machines/enroll-codes", json={"os": os_name, "connection": connection, "name": name,
                                                           "base_url": "https://pc.tail1234.ts.net"})
    assert r.status_code == 200, r.text
    return r.json()


def test_setup_scripts_carry_the_code_and_key_and_parse(client, tmp_path):
    c = _code(client, "macos", "agent", name="家里的 Mac")
    # short enough to type by hand: 8 lower-case letters/digits without look-alikes, a short address
    assert len(c["code"]) == 8 and set(c["code"]) <= set(machine_svc.CODE_ALPHABET)
    assert c["command"] == f"curl -fsSL https://pc.tail1234.ts.net/api/m/{c['code']} | bash"
    r = client.get(f"/api/m/{c['code']}", headers={"Authorization": ""})
    assert r.status_code == 200, r.text
    text = r.text
    # the long address still works, and a code typed in capitals is the same code
    long = client.get(f"{API}/machine-setup/setup.sh", params={"code": c["code"].upper()})
    assert long.status_code == 200 and long.text == text
    assert "@@" not in text and f"CODE='{c['code']}'" in text and "CONNECTION='agent'" in text
    assert machine_svc.public_key() in text and "NAME='家里的 Mac'" in text
    script = tmp_path / "setup.sh"
    script.write_text(text)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    # the agent program can be downloaded with the same code (before it is used up)
    r = client.get(f"{API}/machine-setup/agent.py", params={"code": c["code"]})
    assert r.status_code == 200 and "machine agent" in r.text
    w = _code(client, "windows", "ssh")
    assert w["command"] == f"irm https://pc.tail1234.ts.net/api/m/{w['code']} | iex"
    ps1 = client.get(f"/api/m/{w['code']}").text   # the same short address gives Windows its script
    assert "@@" not in ps1 and machine_svc.public_key() in ps1 and "administrators_authorized_keys" in ps1
    assert ps1.count("{") == ps1.count("}") and ps1.count("(") == ps1.count(")")
    # Windows only joins over SSH; a wrong code gets nothing
    r = client.post(f"{API}/machines/enroll-codes", json={"os": "windows", "connection": "agent",
                                                           "base_url": "https://pc.tail1234.ts.net"})
    assert r.status_code == 422
    assert client.get(f"{API}/machine-setup/setup.sh", params={"code": "wrong-code-123"}).status_code == 403
    assert client.get("/api/m/wrongcod").status_code == 403
    assert client.get(f"{API}/machine-setup/agent.py", params={"code": "wrong-code-123"}).status_code == 403


def _enroll(client, code, **report):
    body = {"code": code, "hostname": "gpu-box", "username": "alex", "tailscale_ip": "100.101.102.103",
            "tailscale_dns": "gpu-box.tail1234.ts.net", "host_key": "ssh-ed25519 " + "A" * 68, "port": 22,
            "gpu": "NVIDIA GeForce RTX 3090, 24576 MiB", **report}
    return client.post(f"{API}/machine-setup/enroll", json=body, headers={"Authorization": ""})


def test_enrolment_is_one_time_and_the_pages_are_admin_only(client):
    c = _code(client, "linux", "ssh", name="3090")
    r = _enroll(client, c["code"])
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "3090" and r.json()["token"] == ""
    assert _enroll(client, c["code"]).status_code == 403   # used up
    machines = client.get(f"{API}/machines").json()
    assert len(machines) == 1
    m = machines[0]
    assert m["os"] == "linux" and m["connection"] == "ssh" and m["host_key_pinned"] is True
    assert m["addresses"] == ["100.101.102.103", "gpu-box.tail1234.ts.net"] and m["info"]["gpu"].startswith("NVIDIA")
    # the same PC as the platform also gets host.docker.internal; a bad host key is refused
    c2 = _code(client, "windows", "ssh", name="my-gamer-pc")
    r = _enroll(client, c2["code"], same_pc_as_platform=True, hostname="MY-GAMER-PC")
    assert r.status_code == 200 and "host.docker.internal" in client.get(f"{API}/machines").json()[1]["addresses"]
    c3 = _code(client)
    assert _enroll(client, c3["code"], host_key="not a key").status_code == 422
    # observers and the public see nothing
    obs = {"Authorization": "Bearer observer-token-1234567"}
    assert client.get(f"{API}/machines", headers=obs).status_code == 403
    assert client.get(f"{API}/terminals", headers=obs).status_code == 403
    assert client.get(f"{API}/machines", headers={"Authorization": ""}).status_code == 401
    # the private key never leaves; the public key is shown for adding a machine by hand
    pub = client.get(f"{API}/machines/public-key").json()["public_key"]
    assert pub.startswith("ssh-ed25519 ") and "PRIVATE" not in pub
    assert (machine_svc.key_dir() / "platform_ed25519").is_file()


def test_machine_agent_token_only_reaches_its_own_terminals(client):
    c = _code(client, "macos", "agent", name="mac")
    tok = _enroll(client, c["code"], host_key="").json()["token"]
    assert len(tok) > 30
    other = _enroll(client, _code(client, "linux", "agent", name="other")["code"], host_key="").json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get(f"{API}/machine-agent/ping", headers=hdr).json()["ok"] is True
    assert client.get(f"{API}/machine-agent/ping", headers={"Authorization": "Bearer nope-nope-nope-nope-nope"}
                      ).status_code == 401
    assert client.post(f"{API}/machine-agent/hello", json={"hostname": "mac", "gpu": "Apple M2"},
                       headers=hdr).status_code == 200
    assert client.get(f"{API}/machines").json()[0]["online"] is True
    # open a terminal on the Mac: the open goes into its outbox
    r = client.post(f"{API}/terminals", json={"machine_id": 1, "cols": 100, "rows": 30})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    actions = client.get(f"{API}/machine-agent/poll", params={"wait": 1}, headers=hdr).json()["actions"]
    assert actions == [{"op": "open", "sid": sid, "cols": 100, "rows": 30}]
    # the other machine's agent cannot write into this terminal; it is told to drop it
    r = client.post(f"{API}/machine-agent/events", json={"events": [{"sid": sid, "out": "evil"}]},
                    headers={"Authorization": f"Bearer {other}"})
    assert r.json()["drop"] == [sid]
    client.post(f"{API}/machine-agent/events", json={"events": [{"sid": sid, "out": "mac$ "}]}, headers=hdr)
    time.sleep(1.2)   # the hub stores output every half second
    log = client.get(f"{API}/terminals/{sid}/log").text
    assert "mac$" in log and "evil" not in log
    # the agent restarted: its old shells are gone, and so is the terminal
    client.post(f"{API}/machine-agent/hello", json={}, headers=hdr)
    t = client.get(f"{API}/terminals/{sid}").json()
    assert t["status"] == "closed" and "小代理重启" in t["closed_reason"]
    # deleting the machine ends its token
    assert client.delete(f"{API}/machines/1").status_code == 204
    assert client.get(f"{API}/machine-agent/ping", headers=hdr).status_code == 401


# --------------------------------------------------------------------------- the agent's steps (no connection)


def _session():
    with session_scope() as s:
        m = s.query(Machine).filter(Machine.name == "box").one_or_none()
        if m is None:
            m = Machine(name="box", os="linux", connection="ssh", addresses=["127.0.0.1"], username="u")
            s.add(m)
            s.flush()
        row = terminal_svc.create(s, m)
        return row.id


def _steps(sid):
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        return [(m.status, dict(m.data or {}), m.text) for m in s.query(ConversationMessage)
                .filter(ConversationMessage.conversation_id == row.conversation_id,
                        ConversationMessage.role == "operator").order_by(ConversationMessage.id)]


def _advance(sid, *, quiet_since, chars, now=None):
    with session_scope() as s:
        return terminal_svc.advance(s, sid, last_output_at=quiet_since, output_chars=chars, now=now)


def _row(sid):
    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        return row.controller, dict(row.agent or {})


def test_agent_types_one_command_waits_for_the_screen_then_finishes(client):
    sid = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="检查终端能不能用")
    assert _row(sid)[0] == "agent"
    drain(5)
    now = time.time()
    # the shell is still printing its login banner: the command waits for the screen to go quiet
    assert _advance(sid, quiet_since=now - 0.2, chars=0, now=now) == []
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now) == ["echo mock-agent-was-here"]
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now + 0.1) == []        # typed once only
    # output arrives; until it settles nothing new is asked
    assert _advance(sid, quiet_since=now + 0.5, chars=40, now=now + 0.6) == []
    assert len(_steps(sid)) == 1
    # old output (the banner, before typing) does not make the screen look settled right after typing
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now + 0.4) == []
    assert len(_steps(sid)) == 1
    with session_scope() as s:
        terminal_svc.append_output(s, sid, "$ echo mock-agent-was-here\r\nmock-agent-was-here\r\n$ ")
    _advance(sid, quiet_since=now + 0.5, chars=40, now=now + 2)
    steps = _steps(sid)
    assert len(steps) == 2 and steps[1][0] == "pending" and steps[0][1]["handled"]
    drain(5)
    _advance(sid, quiet_since=now, chars=40, now=now + 3)
    controller, agent = _row(sid)
    assert controller == "owner" and agent["state"] == "done" and agent["steps"] == 2


def test_a_dangerous_command_waits_for_the_owner(client):
    sid = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="danger: clean up")
    drain(5)
    now = time.time()
    assert _advance(sid, quiet_since=now, chars=0, now=now) == []
    status, data, _ = _steps(sid)[0]
    assert data["confirm"] == "pending" and "删除" in data["danger"]
    t = client.get(f"{API}/terminals/{sid}").json()
    assert t["waiting_confirm"] is not None
    assert any("需要你确认" in m["text"] for m in t["messages"] if m["author"] == "platform")
    msg_id = t["waiting_confirm"]
    with session_scope() as s:
        terminal_svc.decide(s, s.get(TerminalSession, sid), msg_id, True)
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now + 1) == ["rm -rf /tmp/mock-agent-dir"]
    # turned off for this session: no question asked
    sid2 = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid2), goal="danger again", confirm_danger=False)
    drain(5)
    assert _advance(sid2, quiet_since=now - 10, chars=0, now=now) == ["rm -rf /tmp/mock-agent-dir"]


def test_denied_command_is_dropped_and_the_agent_tries_again(client):
    sid = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="danger: clean up")
    drain(5)
    now = time.time()
    _advance(sid, quiet_since=now, chars=0, now=now)
    msg_id = client.get(f"{API}/terminals/{sid}").json()["waiting_confirm"]
    with session_scope() as s:
        terminal_svc.decide(s, s.get(TerminalSession, sid), msg_id, False)
    assert _advance(sid, quiet_since=now, chars=0, now=now + 1) == []
    steps = _steps(sid)
    assert steps[0][1]["dropped"] == "你拒绝了" and steps[1][0] == "pending"
    drain(5)
    # the agent read that it was refused (its history says NOT typed) and chose something else
    assert _advance(sid, quiet_since=now - 10, chars=0, now=now + 2) == ["echo mock-agent-was-here"]


def test_take_over_drops_the_unsent_command_and_hand_back_rereads_the_screen(client):
    sid = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="检查")
    drain(5)
    with session_scope() as s:
        terminal_svc.take_over(s, s.get(TerminalSession, sid))
    now = time.time()
    assert _advance(sid, quiet_since=now, chars=0, now=now) == []   # nothing typed while the owner has it
    controller, agent = _row(sid)
    assert controller == "owner" and agent["state"] == "paused"
    assert _steps(sid)[0][1]["dropped"] == "你接管了"
    with session_scope() as s:
        terminal_svc.hand_back(s, s.get(TerminalSession, sid))
    assert _row(sid)[0] == "agent" and _steps(sid)[-1][0] == "pending"
    assert _steps(sid)[-1][1]["after"] == "handed_back"
    drain(5)
    # a screen that never stops printing (a clock, a progress bar) holds the command only so long
    assert _advance(sid, quiet_since=now + 1, chars=0, now=now + 1) == []
    later = now + 1 + terminal_svc.TYPE_HOLD_MAX_SECONDS
    assert _advance(sid, quiet_since=later, chars=0, now=later) == ["echo mock-agent-was-here"]


def test_need_owner_fail_and_step_budget_hand_the_terminal_back(client):
    for goal, state in (("password please", "paused"), ("fail now", "failed")):
        sid = _session()
        with session_scope() as s:
            terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal=goal)
        drain(10)
        _advance(sid, quiet_since=0, chars=0)
        controller, agent = _row(sid)
        assert controller == "owner" and agent["state"] == state, goal
    sid = _session()
    with session_scope() as s:
        terminal_svc.start_agent(s, s.get(TerminalSession, sid), goal="检查", max_steps=1)
    drain(5)
    now = time.time()
    _advance(sid, quiet_since=now - 10, chars=0, now=now)
    _advance(sid, quiet_since=now, chars=10, now=now + 5)   # settled: would be step 2 of 1
    controller, agent = _row(sid)
    assert controller == "owner" and agent["state"] == "paused"
    with session_scope() as s:
        terminal_svc.hand_back(s, s.get(TerminalSession, sid))
    assert _row(sid)[1]["max_steps"] == 1 + terminal_svc.DEFAULT_MAX_STEPS


def test_question_quotes_the_screen_and_terminal_chats_stay_off_the_answers_page(client):
    sid = _session()
    with session_scope() as s:
        terminal_svc.append_output(s, sid, "$ nvcc --version\r\nbash: nvcc: command not found\r\n$ ")
        terminal_svc.ask(s, s.get(TerminalSession, sid), question="这是什么意思？",
                         quote="bash: nvcc: command not found")
    drain(5)
    msgs = client.get(f"{API}/terminals/{sid}").json()["messages"]
    owner = [m for m in msgs if m["author"] == "owner"][0]
    assert owner["text"].startswith("> bash: nvcc: command not found") and owner["data"]["quote"]
    answer = [m for m in msgs if m["author"] == "agent"][0]
    assert answer["status"] == "done" and "这是什么意思" in answer["text"]
    assert client.get(f"{API}/conversations").json() == []
    # the question's context had the screen and the machine
    from app.models import Conversation
    from app.workflows.chat import terminal_context

    with session_scope() as s:
        row = s.get(TerminalSession, sid)
        conv = s.get(Conversation, row.conversation_id)
        msg = s.get(ConversationMessage, answer["id"])
        _, ctx, role = terminal_context(s, conv, msg)
        assert role == "answerer" and "nvcc: command not found" in ctx["platform"] and "box (linux" in ctx["platform"]


def test_restart_closes_terminals_that_were_open(client):
    sid = _session()
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app):
        pass   # a new start of the api
    t = client.get(f"{API}/terminals/{sid}").json()
    assert t["status"] == "closed" and "平台重启" in t["closed_reason"]


# --------------------------------------------------------------------------- a real SSH server


class FakeSshd:
    """asyncssh server on 127.0.0.1 in its own thread: a tiny shell that answers `echo`."""

    def __init__(self, authorized: str) -> None:
        import asyncssh

        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.typed: list[str] = []
        self.authorized = authorized
        threading.Thread(target=self._run, daemon=True).start()
        assert self.ready.wait(10)

    async def _shell(self, process) -> None:
        if process.command:   # `ssh host cmd`: the connection check
            process.stdout.write(process.command[5:] + "\n" if process.command.startswith("echo ") else "")
            process.exit(0)
            return
        process.stdout.write("fake$ ")
        while True:
            try:
                line = await process.stdin.readline()
            except Exception:  # noqa: BLE001
                break
            if not line:
                break
            cmd = line.strip()
            self.typed.append(cmd)
            if cmd == "exit":
                break
            if cmd.startswith("echo "):
                process.stdout.write(cmd[5:] + "\r\n")
            process.stdout.write("fake$ ")
        process.exit(0)

    def _run(self) -> None:
        import asyncssh

        asyncio.set_event_loop(self.loop)

        async def start():
            return await asyncssh.create_server(
                asyncssh.SSHServer, "127.0.0.1", 0, server_host_keys=[self.host_key],
                authorized_client_keys=asyncssh.import_authorized_keys(self.authorized),
                process_factory=self._shell)

        self.server = self.loop.run_until_complete(start())
        self.port = self.server.sockets[0].getsockname()[1]
        self.ready.set()
        self.loop.run_forever()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture
def sshd():
    pytest.importorskip("asyncssh")
    server = FakeSshd(machine_svc.public_key() + "\n")
    yield server
    server.stop()


def _ssh_machine(client, sshd, host_key=None):
    c = _code(client, "linux", "ssh", name="fake")
    key = host_key or sshd.host_key.export_public_key().decode().strip()
    r = _enroll(client, c["code"], tailscale_ip="127.0.0.1", tailscale_dns="", port=sshd.port, host_key=key)
    assert r.status_code == 200, r.text
    return r.json()["machine_id"]


def _read_until(ws, needle: str, limit: int = 60) -> str:
    seen = ""
    for _ in range(limit):
        msg = ws.receive_json()
        if msg["t"] == "o":
            seen += msg["d"]
            if needle in seen:
                return seen
        if msg["t"] == "closed":
            break
    raise AssertionError(f"{needle!r} not in {seen!r}")


def _wait(client, sid, pred, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        drain(5)
        t = client.get(f"{API}/terminals/{sid}").json()
        if pred(t):
            return t
        time.sleep(0.3)
    raise AssertionError(json.dumps(t, ensure_ascii=False, default=str)[:3000])


def test_ssh_terminal_shared_screen_take_over_and_agent(client, sshd):
    mid = _ssh_machine(client, sshd)
    assert client.post(f"{API}/machines/{mid}/check").json() == {"ok": True, "detail": "经 127.0.0.1 登录成功"}
    r = client.post(f"{API}/terminals", json={"machine_id": mid})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert r.json()["live"] is True and r.json()["controller"] == "owner"
    with client.websocket_connect(f"{API}/ws/terminals/{sid}") as ws:
        ws.send_json({"token": "test-token-123456"})
        _read_until(ws, "fake$")
        ws.send_json({"t": "i", "d": "echo owner-typed\r"})
        _read_until(ws, "owner-typed\r\n")
        # the agent takes the keyboard: the owner's keys are ignored until he takes over
        r = client.post(f"{API}/terminals/{sid}/agent", json={"goal": "检查终端能不能用"})
        assert r.status_code == 200 and r.json()["controller"] == "agent"
        ws.send_json({"t": "i", "d": "echo ignored\r"})
        t = _wait(client, sid, lambda t: t["agent"].get("state") == "done")
        _read_until(ws, "mock-agent-was-here")
    assert "echo ignored" not in sshd.typed and "echo mock-agent-was-here" in sshd.typed
    assert t["controller"] == "owner" and t["agent"]["steps"] == 2
    log = client.get(f"{API}/terminals/{sid}/log").text
    assert "[Agent] echo mock-agent-was-here" in log and "owner-typed" in log
    # an observer cannot even open the socket
    with client.websocket_connect(f"{API}/ws/terminals/{sid}") as ws:
        ws.send_json({"token": "observer-token-1234567"})
        with pytest.raises(Exception):  # noqa: B017 - closed with 4401
            ws.receive_json()
    r = client.post(f"{API}/terminals/{sid}/close")
    assert r.json()["status"] == "closed"
    assert client.post(f"{API}/terminals/{sid}/agent", json={"goal": "x"}).status_code == 409
    assert client.get(f"{API}/machines").json()[0]["last_ok_at"] is not None


def test_ssh_refuses_a_machine_whose_host_key_changed(client, sshd):
    import asyncssh

    other = asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
    mid = _ssh_machine(client, sshd, host_key=other)
    r = client.post(f"{API}/terminals", json={"machine_id": mid})
    assert r.status_code == 502 and "SSH 身份变了" in r.json()["detail"]
    t = client.get(f"{API}/terminals").json()[0]
    assert t["status"] == "closed" and "没连上" in t["closed_reason"]
    assert "SSH 身份变了" in client.get(f"{API}/machines").json()[0]["last_error"]


# --------------------------------------------------------------------------- the machine agent program, for real


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_online(machines, agent, seconds: float = 60) -> None:
    """Until the agent program is connected. Before it says hello it asks nvidia-smi for the graphics card; on WSL only
    finding out that there is no such program took up to 20 s (the Windows folders on PATH, lessons 11a)."""
    end = time.time() + seconds
    while time.time() < end:
        if machines()[0]["online"]:
            return
        time.sleep(0.1)
    agent.kill()
    raise AssertionError(f"the machine agent did not connect within {seconds:.0f} s: {agent.communicate()[0][-2000:]}")


@pytest.mark.skipif(sys.platform == "win32", reason="the machine agent is for macOS / Linux")
def test_machine_agent_program_runs_a_real_shell(client, tmp_path):
    import uvicorn

    from app.main import app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"
    c = _code(client, "linux", "agent", name="pty-box")
    tok = _enroll(client, c["code"], host_key="").json()
    home = tmp_path / "home"
    (home / ".aiops-machine-agent").mkdir(parents=True)
    (home / ".aiops-machine-agent" / "config.json").write_text(json.dumps(
        {"url": base, "token": tok["token"], "machine_id": tok["machine_id"], "name": "pty-box"}))
    program = ROOT / "backend/app/services/machine_setup/machine-agent.py"
    env = {**os.environ, "HOME": str(home), "SHELL": "/bin/sh"}
    check = subprocess.run([sys.executable, str(program), "--check"], env=env, capture_output=True, text=True,
                           timeout=30)
    assert check.returncode == 0 and "能连上平台" in check.stdout, check.stdout + check.stderr
    agent = subprocess.Popen([sys.executable, str(program)], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
    try:
        wait_online(lambda: client.get(f"{API}/machines").json(), agent)
        # a second copy refuses to run (one agent per machine)
        second = subprocess.run([sys.executable, str(program)], env=env, capture_output=True, text=True, timeout=30)
        assert "已经在运行" in second.stdout
        import httpx

        h = {"Authorization": "Bearer test-token-123456"}
        r = httpx.post(f"{base}{API}/terminals", json={"machine_id": tok["machine_id"]}, headers=h, timeout=20)
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        r = httpx.post(f"{base}{API}/terminals/{sid}/agent", json={"goal": "检查终端能不能用"}, headers=h, timeout=20)
        assert r.status_code == 200, r.text
        end = time.time() + 40
        while time.time() < end:
            drain(5)
            t = httpx.get(f"{base}{API}/terminals/{sid}", headers=h, timeout=20).json()
            if t["agent"].get("state") in ("done", "failed"):
                break
            time.sleep(0.3)
        assert t["agent"]["state"] == "done", (t.get("closed_reason"), t["agent"])
        log = httpx.get(f"{base}{API}/terminals/{sid}/log", headers=h, timeout=20).text
        lines = log.replace("\r", "").splitlines()
        # the command ran: its output line is there (a prompt may come first on the same line)
        assert any(ln.endswith("mock-agent-was-here") and "echo" not in ln for ln in lines), log[-2000:]
        httpx.post(f"{base}{API}/terminals/{sid}/close", headers=h, timeout=20)
    finally:
        agent.terminate()
        try:
            agent.wait(10)
        except subprocess.TimeoutExpired:
            agent.kill()
        server.should_exit = True
        th.join(10)


@pytest.mark.skipif(sys.platform == "win32", reason="the machine agent is for macOS / Linux")
def test_machine_agent_skips_a_no_login_shell(monkeypatch):
    """Service users (CI runners, daemons) have /usr/sbin/nologin: the terminal must still open a real shell."""
    import importlib.util

    program = ROOT / "backend/app/services/machine_setup/machine-agent.py"
    spec = importlib.util.spec_from_file_location("machine_agent", program)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("SHELL", "/bin/sh")
    for login in ("/usr/sbin/nologin", "/bin/false", "", "/no/such/shell"):
        got = mod.pick_shell(login)
        assert os.path.basename(got) not in ("nologin", "false") and os.access(got, os.X_OK), (login, got)
    assert mod.pick_shell("/bin/sh") == "/bin/sh"


def test_setup_scripts_brace_every_variable_next_to_chinese_text():
    """macOS ships bash 3.2, which reads UTF-8 bytes after `$NAME` as part of the name ("KIND�: unbound
    variable" under set -u). Every variable in the shell script is written ${NAME}; PowerShell ones are $($x)."""
    import re

    sh = (ROOT / "backend/app/services/machine_setup/setup-unix.sh").read_text(encoding="utf-8")
    assert not re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*", sh)
    ps1 = (ROOT / "backend/app/services/machine_setup/setup-windows.ps1").read_text(encoding="utf-8")
    assert not re.findall(r"\$[A-Za-z_][A-Za-z0-9_:]*[^\x00-\x7F]", ps1)


def test_a_second_start_leaves_one_set_of_tickers(monkeypatch):
    """The machine-agent test above starts the app twice in one process (TestClient + a real uvicorn server, each
    on its own event loop). Both starts used to leave their tickers running, so two tickers drove the same terminal
    at once and Postgres deadlocked on its conversation rows (CI run 49133821000, 2026-12-13): the agent then
    stayed "running" and the test failed now and then. A second start must stop the first one's tickers."""
    from app.services.terminal_hub import Hub

    async def idle(self):
        while True:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(Hub, "_close_leftovers", staticmethod(lambda: None))
    monkeypatch.setattr(Hub, "_tick_forever", idle)
    monkeypatch.setattr(Hub, "_brainstorm_forever", idle)
    h = Hub()
    first = asyncio.new_event_loop()
    th = threading.Thread(target=first.run_forever, daemon=True)
    th.start()
    try:
        asyncio.run_coroutine_threadsafe(h.start(), first).result(10)
        old = (h.ticker, h.bs_ticker)

        async def second():
            await h.start()
            for _ in range(100):
                if all(t.done() for t in old):
                    break
                await asyncio.sleep(0.02)
            assert all(t.cancelled() for t in old), "the first start's tickers are still running"
            assert not h.ticker.done() and not h.bs_ticker.done()
            await h.stop()
            await asyncio.sleep(0.05)
            assert h.ticker.cancelled() and h.bs_ticker.cancelled()

        asyncio.run(second())
    finally:
        first.call_soon_threadsafe(first.stop)
        th.join(10)
        first.close()
