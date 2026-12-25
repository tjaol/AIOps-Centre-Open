#!/usr/bin/env python3
"""AI Ops Centre local CI agent (ADR-154). Runs in WSL as your normal user; standard library only.

It asks the platform for a queued CI run, downloads that commit as a git bundle (no GitHub login and no
GitHub Actions minutes needed), runs `bash scripts/ci.sh` in a fresh folder (tests, then scripts/smoke.sh)
and sends the result back. When the commit has scripts/smoke-windows.ps1, that runs next on Windows itself
(Windows PowerShell, a clean copy in %TEMP%) and must pass too (ADR-187). The platform then marks the commit green or red on GitHub.

With each result it reports how busy the machine was (CPUs, CI runs at the same time, load average). A run
that went red while other runs shared the machine is run once more on its own before it counts as red, and
a ping every minute is the heartbeat that keeps its runs its own (ADR-167/168).

A run the platform marks "windows" (ADR-256) skips ci.sh: GitHub Actions tests that commit on this same PC. When
a git pull changed this file, the agent finishes its runs and starts itself again as the new version.

Start it by double-clicking 本机CI.cmd in the install folder, or in WSL:
    python3 scripts/ci-agent.py            # keep running, check every 20 s
    python3 scripts/ci-agent.py --once     # run at most one queued job, then exit
    python3 scripts/ci-agent.py --check    # only check the connection and the tools CI needs

Credentials: projects/.aiops-ci-agent.json, written by the platform when it starts. That token can only
take CI runs and report them. Address: http://127.0.0.1:<WEB_PORT from .env, default 8080>.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL = HERE.parent
LOG_LIMIT = 1_500_000


def _web_port() -> str:
    env = INSTALL / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("WEB_PORT=") and line.split("=", 1)[1].strip().isdigit():
                return line.split("=", 1)[1].strip()
    return "8080"


def _config() -> tuple[str, str]:
    path = INSTALL / "projects" / ".aiops-ci-agent.json"
    if not path.is_file():
        sys.exit(f"没找到 {path}：先启动平台（它启动时会写这个文件），再运行本机 CI。")
    data = json.loads(path.read_text(encoding="utf-8"))
    base = os.environ.get("AIOPS_URL") or f"http://127.0.0.1:{_web_port()}"
    return base.rstrip("/") + data.get("api", "/api/v1/ci"), data["token"]


class Api:
    """HTTP to the platform. WSL usually reaches Windows' 127.0.0.1 directly (mirrored networking or Docker
    Desktop); when it cannot, the same request goes through Windows' own curl.exe."""

    def __init__(self, base: str, token: str) -> None:
        self.base, self.token, self.via_windows = base, token, False

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        data = json.dumps(body).encode() if body is not None else None
        if not self.via_windows:
            req = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Authorization": f"Bearer {self.token}",
                                                  "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - local platform
                    return resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()
            except (TimeoutError, urllib.error.URLError, ConnectionError):
                if not shutil.which("curl.exe"):
                    raise
                self.via_windows = True
        return self._curl(method, path, data)

    def _curl(self, method: str, path: str, data: bytes | None) -> tuple[int, bytes]:
        marker = b"\n@@AIOPS-STATUS@@"
        cmd = ["curl.exe", "-s", "-X", method, "-H", f"Authorization: Bearer {self.token}",
               "-H", "Content-Type: application/json", "-w", marker.decode() + "%{http_code}", self.base + path]
        if data is not None:
            cmd[1:1] = ["--data-binary", "@-"]
        proc = subprocess.run(cmd, input=data, capture_output=True, timeout=300)
        out = proc.stdout
        body, _, code = out.rpartition(marker)
        if proc.returncode != 0 or not code.strip().isdigit():
            raise ConnectionError(f"curl.exe failed ({proc.returncode}): {proc.stderr.decode(errors='ignore')[:300]}")
        return int(code), body


def _env_text() -> str:
    distro = ""
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                distro = line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    wsl = "WSL" if "microsoft" in platform.release().lower() else platform.system()
    user = os.environ.get("USER") or "?"
    root = " (root!)" if os.geteuid() == 0 else ""
    return f"{distro or platform.platform()} · {wsl} · 用户 {user}{root}"


def check_tools() -> list[str]:
    """What CI usually needs and is missing here, each with the one command that installs it."""
    problems = []
    if not shutil.which("git"):
        problems.append("git 没装：wsl -u root apt-get install -y git")
    if subprocess.run([sys.executable, "-c", "import ensurepip, venv"], capture_output=True).returncode != 0:
        problems.append("python3-venv 没装：wsl -u root apt-get install -y python3-venv")
    return problems


# Slots of this agent running a job right now, each with the most runs it saw going at once (ADR-167).
_SLOTS = threading.Condition()
_RUNNING: dict[str, int] = {}
_SOLO = False   # a red run is being tried again on its own: no slot takes new work meanwhile


_RELOAD = False   # this file changed on disk: no slot takes new work, then main() starts the new version (ADR-256)
_SOURCE = Path(__file__).resolve()


def _new_version(old: bytes) -> bool:
    """This file changed (git pull) and the new one is whole."""
    try:
        now = _SOURCE.read_bytes()
        if now == old:
            return False
        compile(now, str(_SOURCE), "exec")
    except (OSError, SyntaxError, ValueError):
        return False
    return True


def _enter(slot: str) -> int:
    with _SLOTS:
        _RUNNING[slot] = 0
        n = len(_RUNNING)
        for key in _RUNNING:
            _RUNNING[key] = max(_RUNNING[key], n)
        return n


def _leave(slot: str) -> int:
    """Stop counting `slot` as busy; returns the most runs that went on at once while it ran."""
    with _SLOTS:
        peak = _RUNNING.pop(slot, 1)
        _SLOTS.notify_all()
        return peak


def _wait_while_solo() -> None:
    with _SLOTS:
        while _SOLO:
            _SLOTS.wait()


def _solo_begin() -> None:
    """Wait until this slot may run alone: no other solo rerun, and every other running job finished."""
    global _SOLO
    with _SLOTS:
        while _SOLO:
            _SLOTS.wait()
        _SOLO = True
        while _RUNNING:
            _SLOTS.wait()


def _solo_end() -> None:
    global _SOLO
    with _SLOTS:
        _SOLO = False
        _SLOTS.notify_all()


def _load1() -> float | None:
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


class _LoadWatch:
    """The highest 1-minute load average while a run goes on, read every 5 seconds: the busiest moment of a
    test run is in the middle, not at its start or end."""

    def __init__(self) -> None:
        self.peak = _load1()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def _watch(self) -> None:
        while not self._stop.wait(5):
            now = _load1()
            if now is not None and (self.peak is None or now > self.peak):
                self.peak = now

    def __enter__(self) -> _LoadWatch:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        now = _load1()
        if now is not None and (self.peak is None or now > self.peak):
            self.peak = now


_CHILDREN: set[subprocess.Popen] = set()   # running ci.sh processes, each the leader of its own process group


def _stop_children() -> None:
    """The agent stops (Ctrl+C, window closed): stop the CI runs it started. They run in process groups of
    their own (ADR-172) and would otherwise go on with nobody to report them."""
    for proc in list(_CHILDREN):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)


def _rerun_reason(load: dict) -> str:
    """Why a red run deserves one more try on its own (ADR-167), or "" when it does not."""
    if load.get("peak_slots", 1) > 1:
        return "slots"          # another CI run of this agent shared the machine
    cpus, peak = load.get("cpus") or 0, load.get("load1_max")
    if cpus and peak is not None and peak >= cpus:
        return "load"           # the machine was saturated by something else (other runners, builds, ...)
    return ""


def _attempt(api: Api, job: dict) -> tuple[bool, int | None, str]:
    """Download the commit, clone it into a fresh folder and run its CI once: (passed, exit code, output)."""
    rid, sha = job["run_id"], job["sha"]
    work = Path(tempfile.mkdtemp(prefix=f"aiops-ci-{rid}-"))
    log: list[str] = []
    passed, code = False, None
    try:
        status, data = api.call("GET", f"/runs/{rid}/bundle")
        if status != 200:
            raise RuntimeError(f"下载代码失败 HTTP {status}: {data[:300]!r}")
        bundle = work / "run.bundle"
        bundle.write_bytes(data)
        src = work / "src"
        subprocess.run(["git", "clone", "-q", str(bundle), str(src)], check=True, capture_output=True, text=True)
        subprocess.run(["git", "-C", str(src), "checkout", "-q", "--detach", sha], check=True, capture_output=True,
                       text=True)
        if job.get("only") == "windows":
            log.append("[完整测试由 GitHub Actions 在这台电脑上跑，这里只做 Windows 检查（ADR-256）]")
            status, code, win_out = _windows_smoke(src, job)
            passed = status != "failed"
            log += [win_out, f"AIOPS-CI: windows={status}"]
            return passed, 0 if passed else WINDOWS_SMOKE_FAILED, "\n".join(log)
        script = src / "scripts" / "ci.sh"
        if not script.is_file():   # a repository the platform did not make: the platform's own CI steps
            script = work / "ci.sh"
            script.write_text(job["ci_script"], encoding="utf-8")
            log.append("[scripts/ci.sh is not in the repository: using the platform's default CI steps]")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIOPS_")}
        env.update({"CI": "1", "AIOPS_CI": "1"})
        # A process group of its own (ADR-172: ci.sh runs its parts side by side), so a timeout stops every
        # part, and each part's own cleanup removes its containers, not only the top bash.
        proc = subprocess.Popen(["bash", str(script)], cwd=str(src), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        _CHILDREN.add(proc)
        try:
            raw, _ = proc.communicate(timeout=int(job.get("timeout_minutes") or 60) * 60)
            out = raw.decode(errors="replace")
            code, passed = proc.returncode, proc.returncode == 0
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                raw, _ = proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raw, _ = proc.communicate()
            out = (raw or b"").decode(errors="replace") + "\n超时 (timeout)"
        finally:
            _CHILDREN.discard(proc)
        log.append(out)
        if passed:   # ADR-187: then the real Windows check, if the project has one
            status, win_code, win_out = _windows_smoke(src, job)
            if win_out:
                log.append(win_out)
            log.append(f"AIOPS-CI: windows={status}")   # last, so the kept tail of the log has it
            if status == "failed":
                passed, code = False, WINDOWS_SMOKE_FAILED
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        detail = getattr(exc, "stderr", "") or ""
        log.append(f"本机 CI 代理出错：{exc}\n{detail}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return passed, code, "\n".join(log)


WINDOWS_SMOKE = Path("scripts") / "smoke-windows.ps1"
WINDOWS_SMOKE_FAILED = 5        # exit code reported when ci.sh passed but the Windows check did not
WINDOWS_SMOKE_MINUTES = 15


def _windows_temp() -> Path | None:
    """The Windows user's %TEMP% as a WSL path (/mnt/c/Users/<you>/AppData/Local/Temp), or None off WSL."""
    if not shutil.which("powershell.exe") or not shutil.which("wslpath"):
        return None
    try:
        win = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "[IO.Path]::GetTempPath()"],
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout.strip()
        path = subprocess.run(["wslpath", "-u", win], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(path) if path and Path(path).is_dir() else None


def _windows_smoke(src: Path, job: dict) -> tuple[str, int | None, str]:
    """ADR-187: run the project's scripts/smoke-windows.ps1 on Windows itself (Windows PowerShell 5.1, the
    owner's normal user, no console input), from a clean copy of the commit on the Windows disk. Containers
    and WSL cannot catch what only breaks on Windows: PowerShell 5.1 syntax, quoting, paths, encodings.
    Returns (status, exit code, output): status none (no script), skipped (no Windows here), passed, failed."""
    if not (src / WINDOWS_SMOKE).is_file():
        return "none", None, ""
    temp = _windows_temp()
    if temp is None:
        return "skipped", None, "[scripts/smoke-windows.ps1 存在，但这里不是 WSL / 找不到 powershell.exe：没有做 Windows 实机验收]"
    copy = Path(tempfile.mkdtemp(prefix=f"aiops-win-{job['run_id']}-", dir=str(temp)))
    started = time.monotonic()
    try:
        archive = subprocess.run(["git", "-C", str(src), "archive", "--format=tar", "HEAD"], capture_output=True,
                                 check=True, timeout=300)
        subprocess.run(["tar", "-x", "-C", str(copy)], input=archive.stdout, check=True, capture_output=True,
                       timeout=300)
        win_dir = subprocess.run(["wslpath", "-w", str(copy)], capture_output=True, text=True, check=True,
                                 timeout=30).stdout.strip()
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", win_dir + "\\scripts\\smoke-windows.ps1"]
        proc = subprocess.run(cmd, cwd=str(copy), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=WINDOWS_SMOKE_MINUTES * 60)
        out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
        took = round(time.monotonic() - started)
        status = "passed" if proc.returncode == 0 else "failed"
        head = (f"== Windows 实机验收（scripts/smoke-windows.ps1，Windows PowerShell，{win_dir}）："
                f"{'通过' if status == 'passed' else f'没通过（exit {proc.returncode}）'}，{took}s ==")
        return status, proc.returncode, head + "\n" + out[-20000:]
    except subprocess.TimeoutExpired:
        return "failed", None, f"== Windows 实机验收超时（超过 {WINDOWS_SMOKE_MINUTES} 分钟）=="
    except (subprocess.CalledProcessError, OSError) as exc:
        return "skipped", None, f"[Windows 实机验收没能开始：{exc}]"
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def run_job(api: Api, job: dict, runner: str) -> None:
    sha = job["sha"]
    print(f"[{time.strftime('%H:%M:%S')}] {job['project']} {sha[:8]}: 开始", flush=True)
    started = time.monotonic()
    log: list[str] = [f"[local CI agent: {runner} · {_env_text()}]"]
    if job.get("note"):   # e.g. "tested merged with the newest main" (ADR-168)
        log.append(str(job["note"]))
    load: dict = {"cpus": os.cpu_count(), "load1_start": _load1()}
    load["slots"] = _enter(runner)
    try:
        with _LoadWatch() as watch:
            passed, code, out = _attempt(api, job)
    finally:
        load["peak_slots"] = _leave(runner)
    load["load1_max"] = watch.peak
    log.append(out)
    reason = "" if passed or code in (None, 2) else _rerun_reason(load)
    if reason:
        # ADR-167: red on a busy machine. Some tests judge by how long they waited, so load alone can turn
        # them red: run it once more with nothing else of ours going on before calling it red. Exit 2 / no
        # exit code is a machine problem (ADR-156), not something a second try fixes.
        first = round(time.monotonic() - started, 1)
        why = (f"这台电脑上同时有 {load['peak_slots']} 个 CI 在跑" if reason == "slots" else
               f"这台电脑满负荷（1 分钟负载最高 {load['load1_max']}，{load['cpus']} 核）")
        log[-1] = "== 第一次（机器忙时）的最后 200 行 ==\n" + "\n".join(out.splitlines()[-200:])
        log.append(f"[第一次失败（exit {code}）时{why}：等别的 CI 跑完，单独再跑一次；以第二次为准]")
        print(f"[{time.strftime('%H:%M:%S')}] {job['project']} {sha[:8]}: 失败时{why}，单独再跑一次", flush=True)
        _solo_begin()
        try:
            _enter(runner)
            try:
                passed, code_again, out = _attempt(api, job)
            finally:
                _leave(runner)
        finally:
            _solo_end()
        load.update({"solo_rerun": True, "rerun_reason": reason, "first_exit_code": code, "first_duration_s": first})
        code = code_again
        log.append("== 第二次（单独跑） ==\n" + out)
    text = "\n".join(log)[-LOG_LIMIT:]
    duration = round(time.monotonic() - started, 1)
    status, data = _deliver(api, f"/runs/{job['run_id']}/result",
                            {"passed": passed, "exit_code": code, "log": text, "runner": runner,
                             "duration_s": duration, "attempt": job.get("attempt"),
                             "load": {k: v for k, v in load.items() if v is not None}})
    verdict = "通过 ✓" if passed else f"失败 ✗ (exit {code})"
    print(f"[{time.strftime('%H:%M:%S')}] {job['project']} {sha[:8]}: {verdict}，{duration}s"
          + ("" if status == 200 else f"；交结果失败 HTTP {status}: {data[:200]!r}"), flush=True)
    if not passed:
        print("\n".join(text.splitlines()[-25:]), flush=True)


def _deliver(api: Api, path: str, body: dict, tries: int = 20, pause: float = 15) -> tuple[int, bytes]:
    """Hand in a result. The platform may be restarting (a rebuild): try for 5 minutes, or a whole run is lost."""
    for n in range(1, tries + 1):
        try:
            status, data = api.call("POST", path, body)
            if status not in (502, 503, 504) or n == tries:
                return status, data
        except Exception as exc:  # noqa: BLE001 - any connection problem
            if n == tries:
                raise
            print(f"[{time.strftime('%H:%M:%S')}] 平台暂时连不上，{pause:.0f} 秒后再交结果：{exc}", flush=True)
        time.sleep(pause)
    raise AssertionError("unreachable")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="run at most one queued job, then exit")
    ap.add_argument("--check", action="store_true", help="check the connection and tools only")
    ap.add_argument("--interval", type=int, default=20)
    ap.add_argument("--jobs", type=int, default=2, help="CI runs at the same time (default 2)")
    args = ap.parse_args()
    if os.geteuid() == 0:
        print("提醒：请用普通用户运行（你平时的用法），不要用 root。", flush=True)
    if not args.check:
        _single_instance()
        # Closing the window: leave through main's `finally`, which stops the runs this agent started.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    runner = f"{socket.gethostname()}-wsl"
    for problem in check_tools():
        print("缺少：" + problem, flush=True)
    while True:   # at logon Docker may still be starting: wait for the platform instead of giving up
        base, token = _config()
        api = Api(base, token)
        why = ""
        try:
            query = urllib.parse.urlencode({"runner": runner, "env": _env_text(),
                                            "started": "false" if args.check else "true"})
            status, data = api.call("GET", f"/ping?{query}")
        except Exception as exc:  # noqa: BLE001
            why = f"连不上平台 {base}：{exc}\n确认平台在运行（浏览器能打开 {base.split('/api')[0]}）。"
        else:
            if status == 401:
                why = "平台不认这个 CI 令牌：重启一次平台让它重写 projects/.aiops-ci-agent.json。"
            elif status != 200:
                why = f"平台回复 HTTP {status}: {data[:200]!r}"
        if not why:
            break
        if args.check or args.once:
            print(why, flush=True)
            return 2
        print(f"[{time.strftime('%H:%M:%S')}] {why} {args.interval} 秒后再试。", flush=True)
        time.sleep(args.interval)
    queued = json.loads(data).get("queued", 0)
    via = "（经由 Windows curl.exe）" if api.via_windows else ""
    if args.check:
        print(f"连上了 {base}{via}，排队中的 CI：{queued}。环境：{_env_text()}")
        return 0
    print(f"本机 CI 已启动：{runner}，{_env_text()}{via}。同时跑 {args.jobs} 个；排队 {queued} 个；"
          f"每 {args.interval} 秒看一次。Ctrl+C 停止。", flush=True)
    # The heartbeat: a ping every minute, also while every slot is busy. It keeps the agent "online" on the
    # platform, which takes the runs back from an agent it has not heard from for 3 minutes (ADR-168).
    threading.Thread(target=_heartbeat, args=(api, runner), daemon=True).start()
    if args.once:
        try:
            return _loop(api, runner, args.interval, once=True)
        finally:
            _stop_children()
    # Several runs at once (ADR-160): one long run no longer holds every other pull request in the queue.
    workers = [threading.Thread(target=_loop, args=(api, f"{runner}" if n == 0 else f"{runner}-{n + 1}",
                                                    args.interval), daemon=True) for n in range(max(1, args.jobs))]
    for w in workers:
        w.start()
        time.sleep(1)
    global _RELOAD
    source, looked = _SOURCE.read_bytes(), time.monotonic()
    try:
        while any(w.is_alive() for w in workers):
            time.sleep(1)
            if not _RELOAD and time.monotonic() - looked > 60:
                looked = time.monotonic()
                _RELOAD = _new_version(source)
        if _RELOAD:
            print(f"[{time.strftime('%H:%M:%S')}] 代码更新了，换上新版的本机 CI 代理。", flush=True)
            os.execv(sys.executable, [sys.executable, str(_SOURCE), *sys.argv[1:]])
    except KeyboardInterrupt:
        pass
    finally:
        _stop_children()
    return 0


_LOCK = None


def _single_instance() -> None:
    """One agent per machine (ADR-161): a second window waits here and takes over when the first one stops,
    so two agents never take runs under the same name, and a restart never requeues a run that is still alive."""
    import fcntl

    global _LOCK
    path = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / f"aiops-ci-agent-{os.getuid()}.lock"
    _LOCK = open(path, "w")  # noqa: SIM115 - held for the life of the process
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"[{time.strftime('%H:%M:%S')}] 这台电脑上已经有一个本机 CI 代理在跑；这个窗口先等着，"
              "那个停了它就接上。", flush=True)
        fcntl.flock(_LOCK, fcntl.LOCK_EX)


def _heartbeat(api: Api, runner: str) -> None:
    query = urllib.parse.urlencode({"runner": runner, "env": _env_text()})
    while True:
        time.sleep(60)
        try:
            api.call("GET", f"/ping?{query}")
        except Exception:  # noqa: BLE001 - the claim loop reports connection problems
            pass


def _loop(api: Api, runner: str, interval: int, once: bool = False) -> int:
    while True:
        if _RELOAD:
            return 0
        _wait_while_solo()   # ADR-167: a red run is being tried again alone; take nothing new until it is done
        try:
            status, data = api.call("POST", "/claim", {"runner": runner, "env": _env_text()})
            if status == 200:
                run_job(api, json.loads(data), runner)
                continue
            if status != 204:
                print(f"平台回复 HTTP {status}: {data[:200]!r}", flush=True)
        except Exception as exc:  # noqa: BLE001 - keep running through a platform restart
            print(f"[{time.strftime('%H:%M:%S')}] 暂时连不上平台：{exc}", flush=True)
        if once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())
