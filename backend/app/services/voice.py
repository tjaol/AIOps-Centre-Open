"""ADR-241: the owner speaks, the platform writes it down, on this computer: the sound never leaves it.

The model is SenseVoice Small (int8, sherpa-onnx, CPU): Chinese and English with punctuation, a few tenths of a
second for a sentence. It is downloaded once, at the first press of the microphone, into the workspace volume, and
leaves the memory (~400 MB) when nobody has spoken for a while. What was said is tidied by plain rules (`tidy`):
no agent reads it before the owner sends it."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.services.errors import DomainError

log = logging.getLogger(__name__)

RATE = 16_000
MAX_BYTES = 10 * 1024 * 1024
MAX_SECONDS = 6 * 60   # the extension stops at five minutes
IDLE_SECONDS = 15 * 60
REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07"
# name -> (bytes, sha256): a mirror can only hand over exactly these
FILES = {
    "tokens.txt": (315_894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
    "model.int8.onnx": (239_233_841, "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"),
}
TOTAL = sum(size for size, _ in FILES.values())

_state_lock = threading.Lock()
_state: dict[str, Any] = {"running": False, "done": 0, "error": ""}
_model_lock = threading.Lock()   # one sentence at a time
_model: dict[str, Any] = {"lang": "", "recognizer": None, "used": 0.0}


def _dir() -> Path:
    return Path(get_settings().workspace_root) / "voice"


def _here() -> bool:
    """Checked files get their name only once they are whole."""
    return all((_dir() / name).is_file() for name in FILES)


def status() -> dict[str, Any]:
    with _state_lock:
        state = "preparing" if _state["running"] else "ready" if _here() else "failed" if _state["error"] else "missing"
        return {"state": state, "done": TOTAL if state == "ready" else min(_state["done"], TOTAL), "total": TOTAL,
                "error": _state["error"] if state == "failed" else ""}


def prepare(lang: str, proxy: str = "") -> dict[str, Any]:
    """Get the model ready in the background, downloading it when it is not here yet."""
    with _state_lock:
        if not _state["running"]:
            _state.update(running=True, done=TOTAL if _here() else 0, error="")
            threading.Thread(target=_prepare, args=(lang, proxy), name="voice-model", daemon=True).start()
    return status()


def _prepare(lang: str, proxy: str) -> None:
    error = ""
    try:
        if not _here():
            _download(proxy)
        with _model_lock:
            _recognizer(lang)
    except DomainError as exc:
        error = exc.message
    except Exception:  # noqa: BLE001 - said to the owner, who can press again
        log.exception("voice model")
        error = "语音模型没能启动，再点一次话筒试试。"
    finally:
        with _state_lock:
            _state.update(running=False, error=error)


def _download(proxy: str) -> None:
    from app.services.video_fetch import HF_ENDPOINTS

    folder = _dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        proxies = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
        opener = urllib.request.build_opener(*proxies)
        endpoints = list(dict.fromkeys([e for e in (os.environ.get("HF_ENDPOINT"), *HF_ENDPOINTS) if e]))
        before = 0
        for name, (size, digest) in FILES.items():
            if not (folder / name).is_file():
                _fetch(opener, [f"{e}/{REPO}/{name}" for e in endpoints], folder / name, size, digest, before)
            before += size
    except OSError as exc:
        log.warning("voice model not saved: %s", exc)
        raise DomainError("语音模型存不下来：检查电脑的磁盘空间，再点一次话筒。", code="voice_disk") from exc


def _fetch(opener: urllib.request.OpenerDirector, urls: list[str], target: Path, size: int, digest: str,
           before: int) -> None:
    part = target.with_name(target.name + ".part")
    for url in urls * 2:   # goes on where the last try stopped
        have = part.stat().st_size if part.is_file() else 0
        if have > size:
            part.unlink()
            have = 0
        try:
            if have < size:
                req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
                with opener.open(req, timeout=30) as resp:
                    if have and resp.status != 206:
                        have = 0
                    with part.open("ab" if have else "wb") as out:
                        while chunk := resp.read(1 << 18):
                            out.write(chunk)
                            have += len(chunk)
                            with _state_lock:
                                _state["done"] = before + have
                            if have > size:
                                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            log.warning("voice model from %s: %s", url.split("/csukuangfj")[0], exc)
            continue
        if have == size:
            with part.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                    part.replace(target)
                    return
            part.unlink()
            log.warning("voice model from %s: not the expected file", url.split("/csukuangfj")[0])
    raise DomainError("语音模型没下载完（huggingface.co 和 hf-mirror.com 都试过了）。检查网络，或在平台「视频」页"
                      "的设置里填代理，再点一次话筒会接着下载。", code="voice_download")


def _recognizer(lang: str) -> Any:
    """Under `_model_lock`. One language at a time is kept."""
    _model["used"] = time.monotonic()
    if _model["recognizer"] is None or _model["lang"] != lang:
        import sherpa_onnx

        _model["recognizer"] = None
        _model.update(lang=lang, recognizer=sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(_dir() / "model.int8.onnx"), tokens=str(_dir() / "tokens.txt"), language=lang, use_itn=True,
            num_threads=max(1, min(4, (os.cpu_count() or 2) - 1))))
        _forget_later(IDLE_SECONDS)
    return _model["recognizer"]


def _forget_later(seconds: float) -> None:
    timer = threading.Timer(seconds, _forget)
    timer.daemon = True
    timer.start()


def _forget() -> None:
    with _model_lock:
        if _model["recognizer"] is None:
            return
        left = IDLE_SECONDS - (time.monotonic() - _model["used"])
        if left > 0:
            _forget_later(left + 1)
        else:
            _model["recognizer"] = None


def samples(source: Any, max_seconds: int | None = None) -> Any:
    """The sound of a file (a path or a binary stream): 16 kHz, mono, float32."""
    import av
    import numpy as np

    out: list[Any] = []
    count = 0
    with av.open(source) as container:
        to_mono = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        for frame in container.decode(audio=0):
            for piece in to_mono.resample(frame):
                out.append(piece.to_ndarray().reshape(-1))
                count += out[-1].size
            if max_seconds and count > max_seconds * RATE:
                break
        out.extend(piece.to_ndarray().reshape(-1) for piece in to_mono.resample(None))
    if not out:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(out).astype(np.float32) / 32768


def transcribe(recording: bytes, lang: str) -> str:
    if len(recording) > MAX_BYTES:
        raise DomainError("这段录音太长了，分几次说。", code="voice_too_long", status=413)
    if not _here():
        raise DomainError("语音模型还没准备好，再点一次话筒。", code="voice_not_ready", status=409)
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    try:
        sound = samples(io.BytesIO(recording), MAX_SECONDS)
    except Exception as exc:  # noqa: BLE001 - PyAV raises many kinds
        raise DomainError("这段录音读不了，再说一次。", code="voice_unreadable") from exc
    # Only where somebody speaks: given silence, the model makes words up. It also takes at most 30 s at a time.
    spoken = get_speech_timestamps(sound, VadOptions(max_speech_duration_s=25))
    parts = []
    with _model_lock:
        for span in spoken:
            recognizer = _recognizer(lang)
            stream = recognizer.create_stream()
            stream.accept_waveform(RATE, sound[span["start"]:span["end"]])
            recognizer.decode_stream(stream)
            parts.append(stream.result.text.strip())
    text = tidy((" " if lang == "en" else "").join(p for p in parts if p))
    if not text:
        raise DomainError("没听到说话。检查话筒是不是静音，再说一次。", code="voice_silent")
    return text


_MARK = "，。！？；：、,.!?;:"
_RULES = [(re.compile(pattern, flags), new) for pattern, flags, new in (
    # hesitation: 嗯 and 呃 are in no other word; 额 and 唔 only on their own
    (rf"[嗯呃]+[，、,]?|(?:^|(?<=[{_MARK}\s]))[额唔]+[，、,]", 0, ""),
    (r"\b(?:[Uu]m+|[Uu]h+|[Uu]hm+|[Ee]rm?|[Hh]mm+)\b[,.]?\s*", 0, ""),
    # said twice while thinking. Not 我我 or 我们我们: 告诉我我该怎么做 is right
    (r"那个(?:[，、,]?那个)+[，、,]?(?=[我你他她咱])", 0, ""),
    (r"(这个|那个|就是|然后|因为|所以|但是|如果)(?:[，、,]?\1)+", 0, r"\1"),
    (r"([这那])(?:[，、,]?\1)+", 0, r"\1"),
    (r"([我你他她它])(?:[，、,]?\1){2,}", 0, r"\1"),
    (r"\b(I|the|a|to|and|we|of|my)(?:,?\s+\1\b(?!'))+", re.IGNORECASE, r"\1"),
    # 那个 / 就是 with nothing after it is a pause, not a word
    (rf"(?:^|(?<=[{_MARK}]))\s*(?:那个|这个|就是|就是说)[，、,]", 0, ""),
    # what the removals leave behind
    (rf"^[{_MARK}\s]+", 0, ""),
    (r"[，、,]\s*(?=[，。！？；,.!?;])", 0, ""),
    (r"\s{2,}", 0, " "),
)]


def tidy(text: str) -> str:
    """What was meant, without the ums and the words said twice. Nothing is reworded."""
    for pattern, new in _RULES:
        text = pattern.sub(new, text)
    text = text.strip()
    return text[:1].upper() + text[1:]
