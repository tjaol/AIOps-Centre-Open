#!/usr/bin/env python3
"""AI Ops Centre machine agent (ADR-201): lets the platform open shared terminals on this Mac / Linux machine.

It keeps a connection OUT to the platform (over Tailscale) and opens a shell when the platform asks; nothing
listens on this machine. Standard library only (Python 3.8+). Installed and started by the setup script from the
platform's 算力 page; it starts again at login (macOS LaunchAgent / Linux systemd user service).

    python3 agent.py            run (one copy at a time; a second one says so and exits)
    python3 agent.py --check    check the connection to the platform once and exit

Config: ~/.aiops-machine-agent/config.json  {"url", "token", "machine_id", "name"} (only you can read it).
Log:    ~/.aiops-machine-agent/agent.log
The token only lets this program fetch keystrokes for this machine and send its screen output back.
"""

from __future__ import annotations

import codecs
import errno
import fcntl
import http.client
import json
import os
import platform
import pwd
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.parse

VERSION = "1"
HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, ".aiops-machine-agent")
FLUSH_SECONDS = 0.04
MAX_BATCH = 48_000


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)


def load_config() -> dict:
    path = os.path.join(DIR, "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        sys.exit(f"没找到或读不了 {path}：在平台「算力」页重新生成接入命令，在这台机器上运行一次。")
    if not cfg.get("url") or not cfg.get("token"):
        sys.exit(f"{path} 不完整：重新运行一次接入命令。")
    return cfg


class Http:
    """One kept-alive HTTP(S) connection to the platform (one per thread)."""

    def __init__(self, url: str, token: str) -> None:
        parts = urllib.parse.urlsplit(url)
        self.https = parts.scheme == "https"
        self.host = parts.hostname or "127.0.0.1"
        self.port = parts.port or (443 if self.https else 80)
        self.token = token
        self.conn: http.client.HTTPConnection | None = None

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        if self.conn is None:
            if self.https:
                self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout,
                                                        context=ssl.create_default_context())
            else:
                self.conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        self.conn.timeout = timeout
        if self.conn.sock is not None:
            self.conn.sock.settimeout(timeout)
        return self.conn

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": f"aiops-machine-agent/{VERSION}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in (1, 2):
            conn = self._connect(timeout)
            try:
                conn.request(method, "/api/v1" + path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
            except (OSError, http.client.HTTPException):
                self.close()
                if attempt == 2:
                    raise
                continue
            if resp.status == 401:
                raise PermissionError(raw.decode(errors="replace")[:300])
            if resp.status >= 400:
                raise OSError(f"HTTP {resp.status}: {raw.decode(errors='replace')[:300]}")
            return json.loads(raw or b"{}")
        return {}

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None


def describe() -> dict:
    info = {"hostname": socket.gethostname(), "version": VERSION, "os_version": platform.platform(),
            "shell": pwd.getpwuid(os.getuid()).pw_shell}
    try:
        if sys.platform == "darwin":
            info["cpu"] = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True,
                                         text=True, timeout=5).stdout.strip()
            mem = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            info["memory"] = f"{int(mem.strip()) // 2**30} GB" if mem.strip().isdigit() else ""
            info["gpu"] = info["cpu"] if "Apple" in info["cpu"] else ""
        else:
            gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=10)
            info["gpu"] = gpu.stdout.strip().replace("\n", "; ") if gpu.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return info


def pick_shell(login_shell: str) -> str:
    """The user's login shell, unless it is a no-login one (service users): then $SHELL, bash/zsh, sh."""
    default = "/bin/zsh" if sys.platform == "darwin" else "/bin/bash"
    for cand in (login_shell, os.environ.get("SHELL", ""), default, "/bin/bash", "/bin/sh"):
        if cand and os.path.basename(cand) not in ("nologin", "false", "true") \
                and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "/bin/sh"


class Shell:
    def __init__(self, sid: int, cols: int, rows: int) -> None:
        self.sid = sid
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        user = pwd.getpwuid(os.getuid())
        shell = pick_shell(user.pw_shell)
        env = dict(os.environ)
        home = os.environ.get("AIOPS_SHELL_HOME") or user.pw_dir   # the platform's own tests use a scratch home
        env.update({"TERM": "xterm-256color", "HOME": home, "USER": user.pw_name, "SHELL": shell,
                    "AIOPS_TERMINAL": "1"})
        env.setdefault("LANG", "en_US.UTF-8")
        import pty

        pid, fd = pty.fork()
        if pid == 0:   # child: a login shell in the home folder
            try:
                os.chdir(home)
                os.execvpe(shell, [shell, "-l"], env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        self.resize(cols, rows)

    def resize(self, cols: int, rows: int) -> None:
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.kill(self.pid, signal.SIGWINCH)
        except OSError:
            pass

    def write(self, data: str) -> None:
        raw = data.encode()
        while raw:
            try:
                n = os.write(self.fd, raw)
            except OSError as exc:
                if exc.errno == errno.EAGAIN:
                    time.sleep(0.01)
                    continue
                return
            raw = raw[n:]

    def close(self) -> None:
        for sig in (signal.SIGHUP, signal.SIGKILL):
            try:
                os.killpg(os.getpgid(self.pid), sig)
            except OSError:
                pass
            time.sleep(0.2)
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, os.WNOHANG)
        except OSError:
            pass


class Agent:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.shells: dict[int, Shell] = {}
        self.lock = threading.Lock()
        self.out: list[dict] = []
        self.out_lock = threading.Lock()
        self.stop = threading.Event()

    # ---- platform -> machine
    def handle(self, action: dict) -> None:
        op, sid = action.get("op"), int(action.get("sid") or 0)
        if op == "open":
            try:
                opened = Shell(sid, int(action.get("cols") or 120), int(action.get("rows") or 32))
            except OSError as exc:
                self.emit({"sid": sid, "closed": f"开不了 shell：{exc}"})
                return
            with self.lock:
                self.shells[sid] = opened
            log(f"terminal {sid} opened")
        elif op == "input":
            shell = self.shells.get(sid)
            if shell is not None:
                shell.write(str(action.get("data") or ""))
        elif op == "resize":
            shell = self.shells.get(sid)
            if shell is not None:
                shell.resize(int(action.get("cols") or 120), int(action.get("rows") or 32))
        elif op == "close":
            self.drop(sid)

    def drop(self, sid: int) -> None:
        with self.lock:
            shell = self.shells.pop(sid, None)
        if shell is not None:
            shell.close()
            log(f"terminal {sid} closed")

    def poll_forever(self) -> None:
        client = Http(self.cfg["url"], self.cfg["token"])
        delay = 2.0
        while not self.stop.is_set():
            try:
                actions = client.call("GET", "/machine-agent/poll?wait=25", timeout=45).get("actions") or []
                delay = 2.0
            except PermissionError as exc:
                log(f"平台拒绝了这台机器的令牌（机器可能已从平台删除）：{exc}；5 分钟后再试")
                self.stop.wait(300)
                continue
            except Exception as exc:  # noqa: BLE001 - platform restarting, network gone: back off
                log(f"连不上平台：{type(exc).__name__}: {exc}；{int(delay)} 秒后再试")
                self.stop.wait(delay)
                delay = min(delay * 2, 60)
                continue
            for action in actions:
                if isinstance(action, dict):
                    try:
                        self.handle(action)
                    except Exception as exc:  # noqa: BLE001
                        log(f"action failed: {type(exc).__name__}: {exc}")

    # ---- machine -> platform
    def emit(self, event: dict) -> None:
        with self.out_lock:
            self.out.append(event)

    def read_forever(self) -> None:
        while not self.stop.is_set():
            with self.lock:
                fds = {sh.fd: sh for sh in self.shells.values()}
            if not fds:
                time.sleep(0.05)
                continue
            try:
                ready, _, _ = select.select(list(fds), [], [], 0.05)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            for fd in ready:
                shell = fds[fd]
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    with self.lock:
                        self.shells.pop(shell.sid, None)
                    shell.close()
                    self.emit({"sid": shell.sid, "closed": "shell 已退出"})
                    continue
                text = shell.decoder.decode(data)
                if text:
                    self.emit({"sid": shell.sid, "out": text})

    def send_forever(self) -> None:
        client = Http(self.cfg["url"], self.cfg["token"])
        while not self.stop.is_set():
            time.sleep(FLUSH_SECONDS)
            with self.out_lock:
                batch, self.out = self.out, []
            if not batch:
                continue
            merged: list[dict] = []
            for ev in batch:   # consecutive output of one terminal goes as one piece
                if merged and "out" in ev and "out" in merged[-1] and merged[-1]["sid"] == ev["sid"] \
                        and len(merged[-1]["out"]) < MAX_BATCH:
                    merged[-1] = {"sid": ev["sid"], "out": merged[-1]["out"] + ev["out"]}
                else:
                    merged.append(dict(ev))
            for attempt in range(5):
                try:
                    answer = client.call("POST", "/machine-agent/events", {"events": merged}, timeout=20)
                    for sid in answer.get("drop") or []:
                        self.drop(int(sid))   # the platform no longer has this terminal open
                    break
                except Exception as exc:  # noqa: BLE001
                    log(f"sending output failed ({type(exc).__name__}); retrying")
                    time.sleep(min(2 ** attempt, 10))

    def run(self) -> None:
        client = Http(self.cfg["url"], self.cfg["token"])
        delay = 2.0
        while True:
            try:
                client.call("POST", "/machine-agent/hello", describe(), timeout=20)
                break
            except PermissionError as exc:
                log(f"平台拒绝了这台机器的令牌：{exc}；重新运行接入命令。5 分钟后再试")
                time.sleep(300)
            except Exception as exc:  # noqa: BLE001
                log(f"连不上平台 {self.cfg['url']}：{type(exc).__name__}: {exc}；{int(delay)} 秒后再试")
                time.sleep(delay)
                delay = min(delay * 2, 60)
        log(f"已连上平台 {self.cfg['url']}（机器 {self.cfg.get('name', '')}），等待打开终端")
        threads = [threading.Thread(target=f, daemon=True) for f in (self.poll_forever, self.read_forever,
                                                                     self.send_forever)]
        for t in threads:
            t.start()
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        try:
            while not self.stop.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        for sid in list(self.shells):
            self.drop(sid)


def single_instance():  # noqa: ANN201
    os.makedirs(DIR, exist_ok=True)
    handle = open(os.path.join(DIR, "agent.lock"), "w")  # noqa: SIM115 - held for the life of the process
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("小代理已经在运行了（只能运行一个）。", flush=True)
        sys.exit(0)
    return handle


def main() -> None:
    cfg = load_config()
    if "--check" in sys.argv:
        try:
            Http(cfg["url"], cfg["token"]).call("GET", "/machine-agent/ping", timeout=15)
        except Exception as exc:  # noqa: BLE001
            print(f"连不上平台 {cfg['url']}：{type(exc).__name__}: {exc}")
            sys.exit(1)
        print(f"能连上平台 {cfg['url']}，这台机器是「{cfg.get('name', '')}」。")
        return
    lock = single_instance()
    log(f"小代理启动（版本 {VERSION}，进程 {os.getpid()}）")
    Agent(cfg).run()
    lock.close()


if __name__ == "__main__":
    main()
