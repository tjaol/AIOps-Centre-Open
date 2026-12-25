"""Seeing a video's picture on the owner's GPU machine (ADR-209, option chosen by the owner Dec 14, 2026).

After a video is read (services/videos.py) its keyframes are in WORKSPACE_ROOT/video/frames/<id>/. When a vision
machine is configured (`video_vision_machine`: 0 = the first Linux GPU machine reached over SSH, -1 = none) the note
waits in status "vision" and this loop, in the api process (the only one holding the platform's SSH key), takes it:

1. Someone else's booking on the machine (ADR-202), or a GPU already full: skipped, the agents look at the frames.
2. vl.sh is copied over and started: the first time it installs vLLM and downloads the model into ~/aiops/vl
   (pypi / huggingface.co, else their Chinese mirrors), then serves it on 127.0.0.1. It stops by itself after
   20 idle minutes, so the GPU is free again.
3. The frames, with what is said around each one, go over in one tar; describe.py asks the model about them a few
   at a time. The descriptions ([t, text] + an overview) land in note.meta["vision"].
4. The note moves on to "summarize": a worker's agent writes the summary from the frames, these descriptions and
   the transcript. Any failure only adds meta["vision_error"]; the video is never stuck here.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import re
import secrets
import shlex
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import Machine, VideoNote
from app.services import idle, runtime_settings
from app.services.errors import DomainError
from app.services.redact import redact_text

log = logging.getLogger(__name__)

REMOTE_DIR = "~/aiops/vl"
SCRIPTS = Path(__file__).parent / "vision_remote"
LEASE = timedelta(minutes=10)
POLL_SECONDS = 15
INSTALL_MAX = timedelta(minutes=120)   # the first time: vLLM (~5 GB) and the model (~17 GB)
START_MAX = timedelta(minutes=20)      # installed: load the model
DESCRIBE_MAX = 25 * 60                 # seconds for describe.py
MAX_ATTEMPTS = 3
NEED_FREE_MIB = 20000                  # GPU memory the 8B model needs
BATCH = 4
STAGES = {"starting": "准备", "installing": "第一次安装视觉模型（vLLM，约 10–20 分钟）",
          "downloading": "第一次下载视觉模型（约 17 GB）", "loading": "加载视觉模型"}


def _now() -> datetime:
    return datetime.now(UTC)


def _mdict(m: Machine) -> dict[str, Any]:
    return {"id": m.id, "name": m.name, "os": m.os, "connection": m.connection, "addresses": list(m.addresses or []),
            "port": m.port or 22, "username": m.username, "host_key": m.host_key}


def is_mac(m: Machine) -> bool:
    """An Apple Silicon Mac (Ollama runs the model in its shared memory), reached through the small agent or SSH."""
    info = m.info or {}
    return m.os == "macos" and "apple" in (str(info.get("cpu") or "") + str(info.get("gpu") or "")).lower()


def is_gpu_box(m: Machine) -> bool:
    """A Linux machine with an NVIDIA card, over SSH (vLLM)."""
    gpu = str((m.info or {}).get("gpu") or "").lower()
    return m.connection == "ssh" and m.os == "linux" and any(w in gpu for w in ("nvidia", "geforce", "rtx", "tesla"))


def candidates(session: Session) -> list[Machine]:
    """Machines that may describe the frames, in the order they are tried: the chosen one, or (auto) Apple
    Silicon Macs first, then Linux GPU machines. Empty when the setting is -1 or there is none."""
    choice = int(runtime_settings.get(session, "video_vision_machine"))
    if choice < 0:
        return []
    rows = [m for m in session.scalars(select(Machine).order_by(Machine.id)) if is_mac(m) or is_gpu_box(m)]
    if choice > 0:
        return [m for m in rows if m.id == choice]
    return sorted(rows, key=lambda m: (not is_mac(m), m.id))


def machine(session: Session) -> Machine | None:
    """The first machine that would be tried (None: the agents look at the frames alone)."""
    return next(iter(candidates(session)), None)


def model(session: Session, m: Machine | None = None) -> str:
    if m is not None and is_mac(m):
        return str(runtime_settings.get(session, "video_vision_mac_model"))
    return str(runtime_settings.get(session, "video_vision_model"))


# --------------------------------------------------------------------------- the note


def claim(session: Session) -> int | None:
    from app.services import drain

    note = session.scalar(select(VideoNote).where(VideoNote.status == "vision",
                                                  or_(VideoNote.locked_until.is_(None),
                                                      VideoNote.locked_until < func.now()))
                          .order_by(VideoNote.id).with_for_update(skip_locked=True).limit(1))
    if note is None or drain.active(session):   # ADR-206: waiting to rebuild
        return None
    tries = int((note.meta or {}).get("vision_attempts") or 0) + 1
    note.meta = {**(note.meta or {}), "vision_attempts": tries}
    if tries > MAX_ATTEMPTS:
        _to_summary(note, error="看画面时平台中断了好几次，这次只看关键画面。")
        return None
    note.locked_until = _now() + LEASE
    note.stage = "连接看画面的机器"
    note.updated_at = func.now()
    session.flush()
    return note.id


def _to_summary(note: VideoNote, *, vision: dict[str, Any] | None = None, error: str = "") -> None:
    from app.workers.queue import wake_workers

    meta = {**(note.meta or {})}
    if vision is not None:
        meta["vision"] = vision
        meta.pop("vision_error", None)
    if error:
        meta["vision_error"] = redact_text(error)[:400]
    from app.services.videos import stamp

    note.meta = stamp(meta, "vision")
    note.status, note.stage, note.locked_until = "summarize", "排队写总结", None
    note.updated_at = func.now()
    wake_workers(Session.object_session(note))   # type: ignore[arg-type]


def _stage(note_id: int, stage: str) -> None:
    with session_scope() as s:
        note = s.get(VideoNote, note_id)
        if note is not None and note.status == "vision":
            note.stage = stage[:200]
            note.locked_until = _now() + LEASE
            note.updated_at = func.now()


def _finish(note_id: int, *, vision: dict[str, Any] | None = None, error: str = "") -> None:
    with session_scope() as s:
        note = s.get(VideoNote, note_id)
        if note is not None and note.status == "vision":
            _to_summary(note, vision=vision, error=error)


def said_near(transcript: str, t: float) -> str:
    """The transcript line ("[mm:ss] ...", one per ~20 s) that covers time t."""
    best = ""
    for line in transcript.splitlines():
        if not line.startswith("["):
            continue
        stamp, _, text = line[1:].partition("]")
        parts = stamp.split(":")
        if not all(p.isdigit() for p in parts):
            continue
        at = 0
        for p in parts:
            at = at * 60 + int(p)
        if at > t + 1:
            break
        best = text.strip()
    return best[:300]


def job(note: VideoNote) -> tuple[dict[str, Any], Path] | None:
    from app.services import videos

    frames = list((note.meta or {}).get("frames") or [])
    folder = videos.frames_dir(note.id)
    frames = [f for f in frames if (folder / str(f.get("file"))).is_file()]
    if not frames:
        return None
    return ({"title": note.title, "port": 8011, "batch": BATCH,
             "frames": [{"file": f["file"], "t": f["t"], "said": said_near(note.transcript or "", float(f["t"]))}
                        for f in frames]}, folder)


def _tar(spec: dict[str, Any], folder: Path, *, mac: bool = False) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(SCRIPTS / ("vl-mac.sh" if mac else "vl.sh"), arcname="vl.sh")
        tar.add(SCRIPTS / "describe.py", arcname="describe.py")
        if mac:
            tar.add(SCRIPTS / "fetch.py", arcname="fetch.py")
        data = json.dumps(spec, ensure_ascii=False).encode()
        info = tarfile.TarInfo("job.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        for f in spec["frames"]:
            tar.add(folder / f["file"], arcname=f["file"])
    return buf.getvalue()


# --------------------------------------------------------------------------- one-off downloads (the small agent)

DOWNLOAD_TTL = 600.0
_downloads: dict[str, tuple[float, bytes]] = {}


def offer(payload: bytes) -> str:
    """A random token under which `payload` can be fetched once within 10 minutes (GET /api/v1/video-job/<token>)."""
    now = time.monotonic()
    for k, (at, _p) in list(_downloads.items()):
        if now - at > DOWNLOAD_TTL:
            _downloads.pop(k, None)
    token = secrets.token_urlsafe(24)
    _downloads[token] = (now, payload)
    return token


def take(token: str) -> bytes | None:
    hit = _downloads.pop(token, None)
    if hit is None or time.monotonic() - hit[0] > DOWNLOAD_TTL:
        return None
    return hit[1]


# --------------------------------------------------------------------------- the machine


class Remote:
    """A Linux GPU machine over SSH (the platform's key). Tests replace it."""

    def __init__(self, mdict: dict[str, Any]) -> None:
        self.mdict = mdict
        self.conn: Any = None

    async def __aenter__(self) -> Remote:
        from app.services.terminal_hub import ssh_connect

        self.conn, _addr = await ssh_connect(self.mdict)
        return self

    async def __aexit__(self, *_: Any) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()

    async def run(self, command: str, *, timeout: float = 60, data: bytes | None = None) -> tuple[int, str, str]:
        res = await asyncio.wait_for(self.conn.run(f"bash -lc {shlex.quote(command)}", check=False, input=data,
                                                   encoding=None if data is not None else "utf-8"), timeout)

        def text(v: Any) -> str:
            return v.decode(errors="replace") if isinstance(v, bytes) else str(v or "")
        return int(res.exit_status or 0), text(res.stdout), text(res.stderr)

    async def upload(self, jobdir: str, payload: bytes) -> None:
        code, _out, err = await self.run(f"mkdir -p {REMOTE_DIR}/jobs && rm -rf {jobdir} && mkdir -p {jobdir} && "
                                         f"tar -xf - -C {jobdir} && {_move(jobdir)}", timeout=180, data=payload)
        if code:
            raise RuntimeError(f"传画面失败：{err.strip()[:200]}")

    async def status(self, mdl: str) -> str:
        _code, out, _err = await self.run(f"bash {REMOTE_DIR}/vl.sh status {shlex.quote(mdl)}")
        return _last(out) or "stopped"

    async def start(self, mdl: str) -> str:
        _code, out, _err = await self.run(f"AIOPS_HF_RELAY_PORT={int(get_settings().hf_relay_port)} "   # ADR-211
                                          f"bash {REMOTE_DIR}/vl.sh start {shlex.quote(mdl)}")
        return _last(out) or "starting"

    async def describe(self, jobdir: str) -> dict[str, Any]:
        await self.run(f"bash {REMOTE_DIR}/vl.sh touch")
        code, out, err = await self.run(f"python3 {REMOTE_DIR}/describe.py {jobdir}", timeout=DESCRIBE_MAX)
        await self.run(f"rm -rf {jobdir}")
        if code:
            raise RuntimeError("描述画面失败：" + (_last(err) or _last(out) or "?")[:300])
        line = next((ln for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "")
        if not line:
            raise RuntimeError("描述画面失败：没有拿到结果")
        return dict(json.loads(line))


def _move(jobdir: str) -> str:
    """The scripts that came with the frames go next to vl.sh (fetch.py only comes to a Mac)."""
    return (f"for f in vl.sh describe.py fetch.py; do [ ! -f {jobdir}/$f ] || mv -f {jobdir}/$f {REMOTE_DIR}/; done; "
            f"test -f {REMOTE_DIR}/vl.sh")


def _last(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")


class AgentRemote(Remote):
    """A machine reached through the small agent (the Mac): commands run in a platform terminal the owner can watch
    on the 算力 page, each followed by a marker with its exit code; files come from a one-off platform address."""

    def __init__(self, mdict: dict[str, Any]) -> None:
        super().__init__(mdict)
        self.sid = 0
        self.queue: asyncio.Queue[dict[str, Any]] | None = None
        self.base = str(mdict.get("platform_url") or "")

    async def __aenter__(self) -> AgentRemote:
        from app.services.terminal_hub import hub

        if not hub.online(int(self.mdict["id"])):
            raise RuntimeError(f"{self.mdict['name']} 上的小代理不在线（机器睡着了或小代理没开）")
        self.sid = await hub.open(int(self.mdict["id"]), 160, 40)
        sub = hub.subscribe(self.sid)
        if sub is None:
            raise RuntimeError("终端没打开")
        self.queue = sub[0]
        await self.run("stty -echo 2>/dev/null; export PS1='' PROMPT='' RPROMPT='' HISTFILE=/dev/null", timeout=30)
        return self

    async def __aexit__(self, *_: Any) -> None:
        from app.services.terminal_hub import hub

        if self.sid:
            with contextlib.suppress(Exception):
                await hub.close(self.sid, "平台看完视频画面，关掉了这个终端")

    async def run(self, command: str, *, timeout: float = 60, data: bytes | None = None) -> tuple[int, str, str]:
        from app.services.terminal_hub import hub

        live = hub.lives.get(self.sid)
        if live is None or self.queue is None:
            raise RuntimeError("终端已经断开")
        tag = secrets.token_hex(4)
        # the marker is printed with printf, so the typed command itself never matches it
        await live.backend.write(f"{command}; printf '\\n__AIOPS_%s_%s__\\n' {tag} $?\n")
        seen = ""
        marker = re.compile(rf"__AIOPS_{tag}_(\d+)__")
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            left = end - loop.time()
            if left <= 0:
                raise TimeoutError(f"命令超时：{command[:80]}")
            ev = await asyncio.wait_for(self.queue.get(), left)
            if ev.get("t") == "closed":
                raise RuntimeError(f"终端断开了：{ev.get('reason') or ''}")
            if ev.get("t") != "o":
                continue
            seen += str(ev.get("d") or "")
            m = marker.search(seen)
            if m:
                return int(m.group(1)), _ANSI.sub("", seen[:m.start()]), ""

    async def upload(self, jobdir: str, payload: bytes) -> None:
        if not self.base:
            raise RuntimeError("不知道这台机器从哪个地址连平台（在「算力」页重新接入一次）")
        url = f"{self.base}/api/v1/video-job/{offer(payload)}"
        code, out, _err = await self.run(
            f"mkdir -p {REMOTE_DIR}/jobs && rm -rf {jobdir} && mkdir -p {jobdir} && "
            f"curl -fsS --noproxy '*' {shlex.quote(url)} | tar -xf - -C {jobdir} && "
            f"{_move(jobdir)}", timeout=180)
        if code:
            raise RuntimeError(f"传画面失败：{_last(out)[:200]}")


def _gpu_full(gpu: dict[str, Any] | None) -> str:
    if not gpu or not gpu.get("ok"):
        return ""
    for g in gpu.get("gpus") or []:
        free = (g.get("mem_total") or 0) - (g.get("mem_used") or 0)
        if free >= NEED_FREE_MIB:
            return ""
    who = "、".join(sorted({f"{p.get('user') or '?'} 的 {p.get('name')}" for p in gpu.get("processes") or []}))
    return f"显卡显存不够（被{who or '别的程序'}占着）"


async def _on(mdict: dict[str, Any], mdl: str, spec: tuple[dict[str, Any], Path], note_id: int) -> dict[str, Any]:
    """Describe the frames on one machine (raises with a Chinese reason)."""
    from app.services import bookings

    name, mac = mdict["name"], bool(mdict.get("mac"))
    remote_cls = AgentRemote if mdict.get("connection") == "agent" else Remote
    async with remote_cls(mdict) as remote:
        payload = await asyncio.to_thread(_tar, spec[0], spec[1], mac=mac)
        jobdir = f"{REMOTE_DIR}/jobs/{note_id}"
        await remote.upload(jobdir, payload)
        state = await remote.status(mdl)
        if state != "ready":
            if not mac and (state == "stopped" or state.startswith("failed")):
                full = _gpu_full(await bookings.gpu_reading(mdict, fresh=True))
                if full:
                    await remote.run(f"rm -rf {jobdir}")
                    raise RuntimeError(f"{name} 的{full}，这次没占用它")
            state = await remote.start(mdl)
        began, first = _now(), state in ("starting", "installing", "downloading")
        while state != "ready":
            if state.startswith("failed"):
                raise RuntimeError(state.partition(":")[2].strip() or "视觉模型没能启动")
            if state.startswith("stopped"):
                state = await remote.start(mdl)
                continue
            first = first or state in ("installing", "downloading")
            if _now() - began > (INSTALL_MAX if first else START_MAX):
                raise RuntimeError(f"视觉模型{'安装' if first else '启动'}太久，这次先不等了"
                                   "（它会在后台继续，下一个视频就能用）")
            await asyncio.to_thread(_stage, note_id, f"{name}：{STAGES.get(state, state)}")
            await asyncio.sleep(POLL_SECONDS)
            state = await remote.status(mdl)
        label = f"{name} 上的 {mdl.split('/')[-1]} 在看画面（{len(spec[0]['frames'])} 张）"
        await asyncio.to_thread(_stage, note_id, label)
        return await remote.describe(jobdir)


async def see(note_id: int) -> None:
    """Describe one claimed note's frames on the first machine that can; always leaves it in "summarize"."""
    from app.services import bookings, task_machines

    def load() -> tuple[list[tuple[dict[str, Any], str]], Any, list[str]]:
        with session_scope() as s:
            note = s.get(VideoNote, note_id)
            if note is None:
                return [], None, []
            ready, skipped = [], []
            for m in candidates(s):
                held = bookings.held_by_other(s, m.id)
                if held is not None:
                    skipped.append(f"{m.name} 这会儿是 {held.who or '别人'} 的预约时间（{bookings.span(held)}），"
                                   "没占用它")
                    continue
                d = {**_mdict(m), "mac": is_mac(m), "platform_url": task_machines.platform_url(s, m)}
                ready.append((d, model(s, m)))
            return ready, job(note), skipped

    todo, spec, errors = await asyncio.to_thread(load)
    if spec is None:
        await asyncio.to_thread(_finish, note_id, error="没有截到关键画面")
        return
    if not todo and not errors:
        errors = ["没有设置看画面的机器"]
    for mdict, mdl in todo:
        try:
            out = await _on(mdict, mdl, spec, note_id)
        except DomainError as exc:
            errors.append(f"{mdict['name']}：连不上（{exc.message}）")
            continue
        except Exception as exc:  # noqa: BLE001 - try the next machine; the video goes on regardless
            log.info("video %s: vision on %s failed: %s", note_id, mdict["name"], exc)
            errors.append(f"{mdict['name']}：{str(exc) or type(exc).__name__}")
            continue
        items = [{"t": float(x.get("t") or 0), "text": redact_text(str(x.get("text") or ""))[:600]}
                 for x in out.get("items") or [] if x.get("text")]
        if not items:
            errors.append(f"{mdict['name']}：视觉模型没有给出描述")
            continue
        vision = {"machine": mdict["name"], "model": mdl, "items": items, "seconds": int(out.get("seconds") or 0),
                  "overview": redact_text(str(out.get("overview") or ""))[:3000]}
        await asyncio.to_thread(_finish, note_id, vision=vision, error="；".join(errors))
        return
    await asyncio.to_thread(_finish, note_id, error="；".join(errors))


async def run_once() -> bool:
    def take() -> int | None:
        with session_scope() as s:
            return claim(s)

    note_id = await asyncio.to_thread(take)
    if note_id is None:
        return False
    await see(note_id)
    return True


async def forever() -> None:
    await asyncio.sleep(30)   # after the api has settled (and out of the way of tests, which call run_once)
    while True:
        try:
            while await run_once():
                pass
        except Exception:  # noqa: BLE001 - the loop must keep going
            log.exception("video vision loop failed")
        await idle.watch.nap(POLL_SECONDS / 3, "pages")   # ADR-254
