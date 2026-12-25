"""Reading a video for the agents (ADR-209): details, subtitles, or a transcript of its audio.

No database here: `fetch(url, options, progress)` returns what was found, and services/videos.py stores it.

1. yt-dlp reads the video's details (title, author, length, description, chapters, tags) without downloading it.
   YouTube, Bilibili, Douyin, Kuaishou, Xiaohongshu, TikTok, Vimeo and ~1800 other sites. YouTube's player
   challenge is solved with the Node.js already in the image (yt-dlp-ejs).
2. Subtitles first (fast and exact): the uploader's own, then the site's automatic ones in the video's language.
3. No subtitles: the audio is downloaded (audio only when the site offers it) and transcribed on the CPU with
   faster-whisper. The model is downloaded once into the workspace volume (huggingface.co, then the hf-mirror.com
   mirror for networks that cannot reach it).
4. Nothing worked: the details alone, and the caller says so.
5. The picture (`keyframes`): a small copy of the video (480p at most, no sound) and its keyframes where the scene
   changes, as JPEG files with their times. Agents look at them; a vision model on the owner's GPU machine
   describes them (services/video_vision.py).

Errors are turned into Chinese reasons the owner can act on (proxy, cookies, private video ...).
"""

from __future__ import annotations

import copy
import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import get_settings

log = logging.getLogger(__name__)

MAX_TRANSCRIPT_CHARS = 400_000
MAX_AUDIO_BYTES = 600 * 1024 * 1024
SUB_EXTS = ("json3", "srv1", "vtt", "srt", "json", "srv3", "srv2", "ttml")
PREFERRED_LANGS = ("zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW", "zh-HK", "en", "en-US", "en-GB")
CJK_SITES = ("bilibili", "douyin", "kuaishou", "xiaohongshu", "ixigua", "weibo")
HF_ENDPOINTS = ("https://huggingface.co", "https://hf-mirror.com")


class FetchError(Exception):
    """Reading the video failed; `reason` is for the owner (Chinese)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass
class Options:
    transcribe: bool = True
    whisper_model: str = "small"
    max_minutes: int = 90
    proxy: str = ""
    cookie_file: str = ""
    frames: int = 32                  # keyframes at most (0: no pictures)


@dataclass
class Result:
    title: str = ""
    uploader: str = ""
    duration: int = 0
    site: str = ""
    webpage_url: str = ""
    video_id: str = ""
    language: str = ""
    source: str = "metadata"          # subtitles / transcript / metadata
    transcript: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    note: str = ""                    # why there is no transcript, when there is none
    live: bool = False


Progress = Callable[[str], None]


def data_dir() -> Path:
    d = Path(get_settings().workspace_root) / "video"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cookie_path() -> Path:
    return data_dir() / "cookies.txt"


# --------------------------------------------------------------------------- errors


def explain(exc: BaseException) -> str:
    """A Chinese reason the owner can act on."""
    text = str(exc)
    low = text.lower()
    if "fresh cookies" in low or "cookies" in low and ("needed" in low or "required" in low or "--cookies" in low):
        return "这个网站要求 Cookie 才能读取：到「视频」页的设置里粘贴浏览器导出的 cookies.txt 后点「重新看」。"
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube 要求登录确认不是机器人：在「视频」页设置里粘贴 YouTube 的 cookies.txt，"
                "或换个代理后点「重新看」。")
    if "private" in low or "members-only" in low or "login" in low or "登录" in text:
        return "视频需要登录或权限才能看（私密 / 会员 / 付费）：粘贴有权限账号的 cookies.txt 后再试。"
    if "unsupported url" in low:
        return "平台不认识这个网址的视频（yt-dlp 不支持这个网站），Agent 只能看网页本身。"
    if "not available" in low or "unavailable" in low or "404" in low or "removed" in low or "deleted" in low:
        return "视频不存在、已删除或在你所在的地区看不了。"
    if "geo" in low and "restrict" in low:
        return "视频有地区限制：在「视频」页设置里填一个能看这个视频的代理后再试。"
    if any(w in low for w in ("timed out", "timeout", "connection", "network is unreachable", "name or service",
                              "temporary failure", "proxy", "ssl", "reset by peer", "getaddrinfo")):
        return ("连不上视频网站（网络或代理问题）。YouTube 这类网站在国内要代理：在「视频」页设置里填代理，例如 "
                "http://host.docker.internal:7890（Clash / v2rayN 的本机端口），再点「重新看」。")
    if "http error 403" in low or "403" in low:
        return "视频网站拒绝了请求（403）。可能要 Cookie 或换代理：到「视频」页设置里补上后点「重新看」。"
    if "http error 429" in low or "too many requests" in low:
        return "视频网站暂时限制了访问频率（429），过一会儿点「重新看」。"
    return "读取视频失败：" + text[:300]


# --------------------------------------------------------------------------- yt-dlp


class _Log:
    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        log.debug("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        log.info("yt-dlp: %s", msg)


def _ydl_opts(opts: Options) -> dict[str, Any]:
    o: dict[str, Any] = {
        "quiet": True, "no_warnings": True, "noprogress": True, "skip_download": True, "noplaylist": True,
        "socket_timeout": 30, "retries": 3, "extractor_retries": 2, "logger": _Log(),
        "cachedir": str(data_dir() / "yt-dlp-cache"),
        # YouTube's player challenge: the Node.js that ships in the image for Codex (deno when there is one)
        "js_runtimes": {"deno": {}, "node": {}},
    }
    if opts.proxy:
        o["proxy"] = opts.proxy
    if opts.cookie_file and Path(opts.cookie_file).is_file():
        o["cookiefile"] = opts.cookie_file
    return o


def _site(info: dict[str, Any]) -> str:
    key = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    for name in ("youtube", "bilibili", "douyin", "kuaishou", "xiaohongshu", "tiktok", "vimeo", "ixigua", "weibo"):
        if name in key:
            return name
    return key[:32] or "web"


def _meta(info: dict[str, Any]) -> dict[str, Any]:
    chapters = [{"start": int(c.get("start_time") or 0), "title": str(c.get("title") or "")[:200]}
                for c in (info.get("chapters") or [])[:80] if isinstance(c, dict)]
    return {
        "description": str(info.get("description") or "")[:6000],
        "tags": [str(t)[:60] for t in (info.get("tags") or [])[:30]],
        "chapters": chapters,
        "upload_date": str(info.get("upload_date") or ""),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "thumbnail": str(info.get("thumbnail") or ""),
        "channel": str(info.get("channel") or info.get("uploader") or ""),
        "webpage_url": str(info.get("webpage_url") or ""),
        "categories": [str(c)[:60] for c in (info.get("categories") or [])[:10]],
        # ADR-219: the picture size, for the 时长与画幅 of a 生成提示词
        "width": info.get("width") if isinstance(info.get("width"), int) else None,
        "height": info.get("height") if isinstance(info.get("height"), int) else None,
    }


def _info(url: str, opts: Options) -> dict[str, Any]:
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_opts(opts)) as ydl:
        info = ydl.extract_info(url, download=False)
        if not isinstance(info, dict):
            raise FetchError("读取视频失败：没有得到视频信息")
        if info.get("_type") == "playlist":   # e.g. a Bilibili page with several parts: the first one
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
            if not entries:
                raise FetchError("这个链接是一个空的合集 / 播放列表")
            first = entries[0]
            if first.get("_type") == "url" and first.get("url"):
                first = ydl.extract_info(str(first["url"]), download=False) or first
            info = {**first, "playlist_title": info.get("title")}
        return ydl.sanitize_info(info)


# --------------------------------------------------------------------------- subtitles


def _ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def _clock(value: str) -> float:
    """00:01:02.500 / 01:02,5 / 62.5 / 62.5s -> seconds."""
    v = value.strip().replace(",", ".").rstrip("s")
    parts = v.split(":")
    try:
        total = 0.0
        for p in parts:
            total = total * 60 + float(p)
        return total
    except ValueError:
        return 0.0


_TAG = re.compile(r"<[^>]+>")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", text))).strip()


def parse_subtitles(data: str, ext: str) -> list[tuple[float, str]]:
    """(start seconds, text) cues from json3 / srv1 / srv2 / srv3 / ttml / vtt / srt / Bilibili json."""
    data = data.lstrip("﻿")
    cues: list[tuple[float, str]] = []
    stripped = data.lstrip()
    if ext in ("json3", "json") or stripped.startswith("{"):
        try:
            obj = json.loads(data)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for ev in obj.get("events") or []:      # YouTube json3
                text = "".join(str(s.get("utf8") or "") for s in ev.get("segs") or [])
                if text.strip():
                    cues.append((float(ev.get("tStartMs") or 0) / 1000, _clean(text)))
            for b in obj.get("body") or []:         # Bilibili
                if str(b.get("content") or "").strip():
                    cues.append((float(b.get("from") or 0), _clean(str(b["content"]))))
            return cues
    if stripped.startswith("<"):
        for m in re.finditer(r"<(?:text|p)\b([^>]*)>(.*?)</(?:text|p)>", data, flags=re.S):
            attrs, body = m.group(1), m.group(2)
            at = re.search(r'\b(?:start|begin|t)="([^"]+)"', attrs)
            if at is None:
                continue
            raw = at.group(1)
            sec = float(raw) / 1000 if re.search(r'\bt="', attrs) and raw.isdigit() else _clock(raw)
            text = _clean(html.unescape(re.sub(r"<br\s*/?>", " ", body)))   # YouTube escapes twice
            if text:
                cues.append((sec, text))
        return cues
    # vtt / srt: a timing line, then text lines until a blank line
    lines = data.splitlines()
    i = 0
    while i < len(lines):
        timing = re.match(r"\s*([\d:.,]+)\s*-->\s*([\d:.,]+)", lines[i])
        if not timing:
            i += 1
            continue
        start = _clock(timing.group(1))
        i += 1
        body = []
        while i < len(lines) and lines[i].strip():
            body.append(lines[i])
            i += 1
        text = _clean(" ".join(body))
        if text:
            cues.append((start, text))
    return cues


def compact(cues: list[tuple[float, str]], *, span: float = 20.0, max_chars: int = 240) -> str:
    """Cues -> "[mm:ss] text" lines of ~20 s each; the rolling repeats of automatic captions removed."""
    out: list[str] = []
    cur_start: float | None = None
    cur: list[str] = []
    prev = ""
    for start, raw in sorted(cues, key=lambda c: c[0]):
        text = raw
        if raw == prev:
            continue
        if prev and raw.startswith(prev):      # rolling auto-captions repeat the previous line, then add to it
            text = raw[len(prev):].strip()
        prev = raw
        if not text:
            continue
        if cur_start is not None and (start - cur_start >= span or sum(len(x) for x in cur) >= max_chars):
            out.append(f"[{_ts(cur_start)}] " + " ".join(cur))
            cur, cur_start = [], None
        if cur_start is None:
            cur_start = start
        cur.append(text)
    if cur and cur_start is not None:
        out.append(f"[{_ts(cur_start)}] " + " ".join(cur))
    return "\n".join(out)[:MAX_TRANSCRIPT_CHARS]


def _choose(tracks: dict[str, Any], prefs: list[str]) -> tuple[str, dict[str, Any]] | None:
    usable = {lang: fmts for lang, fmts in (tracks or {}).items()
              if fmts and lang not in ("live_chat", "danmaku", "rechat") and isinstance(fmts, list)}
    for lang in prefs:
        if lang in usable:
            fmt = _best_format(usable[lang])
            if fmt:
                return lang, fmt
    for lang, fmts in usable.items():
        fmt = _best_format(fmts)
        if fmt:
            return lang, fmt
    return None


def _best_format(fmts: list[dict[str, Any]]) -> dict[str, Any] | None:
    by_ext = {str(f.get("ext") or ""): f for f in fmts if isinstance(f, dict) and (f.get("url") or f.get("data"))}
    for ext in SUB_EXTS:
        if ext in by_ext:
            return by_ext[ext]
    return next(iter(by_ext.values()), None)


def _subtitles(info: dict[str, Any], opts: Options) -> tuple[str, str] | None:
    """(transcript, language) from the best subtitle track, or None."""
    orig = str(info.get("language") or "")
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    prefs_manual = [orig, *PREFERRED_LANGS, "ai-zh"] if orig else [*PREFERRED_LANGS, "ai-zh"]
    # automatic captions: the original language (YouTube marks it "-orig"), not one of the machine translations
    orig_auto = [k for k in auto if k.endswith("-orig")] + ([orig] if orig else [])
    choices: list[tuple[str, dict[str, Any]]] = []
    picked = _choose(manual, [p for p in prefs_manual if p])
    if picked:
        choices.append(picked)
    picked = _choose({k: v for k, v in auto.items() if k in orig_auto or not orig_auto}, orig_auto or ["en", "zh-Hans"])
    if picked:
        choices.append(picked)
    import yt_dlp

    for lang, fmt in choices:
        try:
            data = fmt.get("data")
            if not data:
                with yt_dlp.YoutubeDL(_ydl_opts(opts)) as ydl:
                    data = ydl.urlopen(str(fmt["url"])).read().decode("utf-8", errors="replace")
            text = compact(parse_subtitles(str(data), str(fmt.get("ext") or "")))
            if len(text) >= 20:
                return text, lang.removesuffix("-orig")
        except Exception as exc:  # noqa: BLE001 - try the next track, then the audio
            log.info("subtitle %s failed: %s", lang, exc)
    return None


# --------------------------------------------------------------------------- audio -> text


def _download(o: dict[str, Any], url: str, info: dict[str, Any] | None) -> None:
    """Download with the details already read (no second visit to the page, so no second bot check and a few
    seconds saved); from the address again when those no longer work (expired format links)."""
    import yt_dlp

    if info and info.get("formats"):
        try:
            with yt_dlp.YoutubeDL(o) as ydl:
                ydl.process_ie_result(copy.deepcopy(info), download=True)
            return
        except Exception as exc:  # noqa: BLE001 - read the page again
            log.info("download from the saved details failed (%s), reading %s again", exc, url)
    with yt_dlp.YoutubeDL(o) as ydl:
        ydl.download([url])


def _download_audio(url: str, opts: Options, dest: Path, *, info: dict[str, Any] | None = None) -> Path:
    o = {**_ydl_opts(opts), "skip_download": False, "outtmpl": str(dest / "audio.%(ext)s"),
         # audio only when the site offers it, else the smallest file with sound
         "format": "bestaudio[filesize<300M]/bestaudio[filesize_approx<300M]/bestaudio/worst[acodec!=none]/worst",
         "max_filesize": MAX_AUDIO_BYTES, "overwrites": True, "postprocessors": []}
    _download(o, url, info)
    files = [p for p in dest.iterdir() if p.is_file() and p.name.startswith("audio.") and not p.name.endswith(".part")]
    if not files:
        raise FetchError("没能下载视频的声音（文件太大或网站不给下载）")
    return max(files, key=lambda p: p.stat().st_size)


def model_dir(name: str, proxy: str = "") -> str:
    """The faster-whisper model, downloaded once into the workspace volume (huggingface.co, then hf-mirror.com)."""
    from faster_whisper.utils import _MODELS
    from huggingface_hub import snapshot_download

    repo = _MODELS.get(name, name)
    cache = data_dir() / "models"
    patterns = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]
    try:
        return str(snapshot_download(repo, cache_dir=str(cache), allow_patterns=patterns, local_files_only=True))
    except Exception:  # noqa: BLE001 - not downloaded yet
        pass
    endpoints = [os.environ["HF_ENDPOINT"]] if os.environ.get("HF_ENDPOINT") else []
    endpoints += [e for e in HF_ENDPOINTS if e not in endpoints]
    saved = {k: os.environ.get(k) for k in ("HTTPS_PROXY", "HTTP_PROXY")}
    if proxy and not saved["HTTPS_PROXY"]:
        os.environ["HTTPS_PROXY"] = os.environ["HTTP_PROXY"] = proxy
    errors = []
    try:
        for ep in endpoints:
            try:
                return str(snapshot_download(repo, cache_dir=str(cache), allow_patterns=patterns, endpoint=ep))
            except Exception as exc:  # noqa: BLE001 - try the mirror
                errors.append(f"{ep}: {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    raise FetchError("语音转写模型下载失败（huggingface.co 和 hf-mirror.com 都连不上）。在「视频」页设置里填代理后点"
                     "「重新看」。", "; ".join(errors))


def transcribe(path: Path, opts: Options, progress: Progress, *, chinese_hint: bool, duration: int) -> tuple[str, str]:
    """(transcript, language) of an audio / video file, on the CPU."""
    from faster_whisper import WhisperModel

    from app.services import voice

    progress(f"准备语音转写模型（{opts.whisper_model}，第一次要下载）")
    model = WhisperModel(model_dir(opts.whisper_model, opts.proxy), device="cpu", compute_type="int8",
                         cpu_threads=max(1, min(8, (os.cpu_count() or 2) - 1)))
    prompt = "以下是普通话的句子，使用简体中文和标点符号。" if chinese_hint else None
    # decoded here: faster-whisper 1.2.1 opens files with an option that PyAV 19 no longer has
    segments, info = model.transcribe(voice.samples(str(path)), beam_size=1, vad_filter=True, initial_prompt=prompt,
                                      condition_on_previous_text=False)
    cues: list[tuple[float, str]] = []
    total = duration or int(getattr(info, "duration", 0) or 0)
    last_report = 0.0
    for seg in segments:
        if seg.text.strip():
            cues.append((float(seg.start), seg.text.strip()))
        if time.monotonic() - last_report > 20:
            last_report = time.monotonic()
            progress(f"语音转写中 {_ts(seg.end)}" + (f" / {_ts(total)}" if total else ""))
    return compact(cues), str(getattr(info, "language", "") or "")


# --------------------------------------------------------------------------- all together


def read_info(url: str, opts: Options, progress: Progress) -> tuple[dict[str, Any], Result]:
    """The video's details (one yt-dlp call): (info for the downloads that follow, a Result without the words)."""
    progress("读取视频信息")
    try:
        info = _info(url, opts)
    except FetchError:
        raise
    except Exception as exc:  # noqa: BLE001 - yt-dlp raises many kinds
        raise FetchError(explain(exc), f"{type(exc).__name__}: {str(exc)[:500]}") from exc
    res = Result(title=str(info.get("title") or "")[:500],
                 uploader=str(info.get("uploader") or info.get("channel") or "")[:300],
                 duration=int(info.get("duration") or 0), site=_site(info),
                 webpage_url=str(info.get("webpage_url") or url), video_id=str(info.get("id") or ""),
                 language=str(info.get("language") or ""), meta=_meta(info))
    if info.get("is_live") or info.get("live_status") == "is_live":
        res.note = "这是正在进行的直播，只读到了标题和简介。"
        res.live = True
    return info, res


def fetch(url: str, opts: Options, progress: Progress) -> Result:
    """Details and words (subtitles, else a transcript of the audio)."""
    info, res = read_info(url, opts, progress)
    return res if res.live else read_words(info, res, url, opts, progress)


def read_words(info: dict[str, Any], res: Result, url: str, opts: Options, progress: Progress) -> Result:
    """`res` with the words: the best subtitle track, else the audio transcribed on the CPU, else a note why not."""
    progress("找字幕")
    try:
        subs = _subtitles(info, opts)
    except Exception as exc:  # noqa: BLE001
        log.info("subtitles failed for %s: %s", url, exc)
        subs = None
    if subs:
        res.transcript, lang = subs
        res.language = lang or res.language
        res.source = "subtitles"
        return res
    if not opts.transcribe:
        res.note = "视频没有字幕，语音转写在设置里关着，只读到了标题和简介。"
        return res
    if res.duration and res.duration > opts.max_minutes * 60:
        res.note = (f"视频没有字幕，长 {_ts(res.duration)}，超过语音转写的上限 {opts.max_minutes} 分钟"
                    "（「视频」页设置里可以调），只读到了标题和简介。")
        return res
    tmp = Path(tempfile.mkdtemp(prefix="aiops-video-"))
    try:
        progress("没有字幕，下载声音")
        try:
            audio = _download_audio(str(info.get("webpage_url") or url), opts, tmp, info=info)
        except FetchError as exc:
            res.note = exc.reason + " 只读到了标题和简介。"
            return res
        except Exception as exc:  # noqa: BLE001
            res.note = explain(exc) + " 只读到了标题和简介。"
            return res
        chinese = res.site in CJK_SITES or bool(re.search(r"[一-鿿]", res.title))
        try:
            res.transcript, lang = transcribe(audio, opts, progress, chinese_hint=chinese, duration=res.duration)
        except FetchError as exc:
            res.note = exc.reason
            return res
        except Exception as exc:  # noqa: BLE001 - e.g. a model that cannot load
            log.warning("transcription failed for %s", url, exc_info=True)
            res.note = f"语音转写失败（{type(exc).__name__}: {str(exc)[:200]}），只读到了标题和简介。"
            return res
        if res.transcript:
            res.source = "transcript"
            res.language = lang or res.language
        else:
            res.note = "语音转写没有听出说话（可能是纯音乐或没有人声），只读到了标题和简介。"
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- picture -> keyframes

MAX_VIDEO_BYTES = 400 * 1024 * 1024
FRAME_WIDTH = 640


def _download_video(url: str, opts: Options, dest: Path, *, info: dict[str, Any] | None = None) -> Path:
    """A small copy for looking at: 480p at most, video only (no ffmpeg needed to merge), H.264 preferred."""
    o = {**_ydl_opts(opts), "skip_download": False, "outtmpl": str(dest / "video.%(ext)s"),
         "format": ("bv*[height<=480][vcodec^=avc1]/bv*[height<=480][vcodec!=none]/b[height<=480]/"
                    "wv*[vcodec!=none]/w[vcodec!=none]/b"),
         "max_filesize": MAX_VIDEO_BYTES, "overwrites": True, "postprocessors": []}
    _download(o, url, info)
    files = [p for p in dest.iterdir() if p.is_file() and p.name.startswith("video.") and not p.name.endswith(".part")]
    if not files:
        raise FetchError("没能下载视频画面（文件太大或网站不给下载）")
    return max(files, key=lambda p: p.stat().st_size)


def _pick(cands: list[tuple[float, float]], limit: int, duration: float) -> list[float]:
    """Times of at most `limit` frames: the first one, then the biggest scene changes, spread over the video."""
    if not cands or limit <= 0:
        return []
    gap = max(2.0, duration / (limit * 2.5)) if duration else 2.0
    chosen = [cands[0][0]]
    for t, _score in sorted(cands[1:], key=lambda c: -c[1]):
        if len(chosen) >= limit:
            break
        if all(abs(t - c) >= gap for c in chosen):
            chosen.append(t)
    return sorted(chosen)


def keyframes(path: Path, out_dir: Path, limit: int, progress: Progress, *, duration: int = 0) -> list[dict[str, Any]]:
    """[{file, t}] of JPEG keyframes in `out_dir`. Only the stream's key frames are decoded (fast, even for an
    hour), each compared with the last kept one on a tiny grey copy; a picture that stays long is sampled again."""
    import av
    import numpy as np

    out_dir.mkdir(parents=True, exist_ok=True)
    cands: list[tuple[float, float]] = []
    images: dict[float, Any] = {}
    last: Any = None
    last_t = -1e9
    reported = time.monotonic()
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise FetchError("下载到的文件里没有画面")
        stream = container.streams.video[0]
        stream.codec_context.skip_frame = "NONKEY"
        total = duration or (float(container.duration) / 1e6 if container.duration else 0.0)
        for frame in container.decode(stream):
            if frame.pts is None or frame.time_base is None:
                continue
            t = float(frame.pts * frame.time_base)
            tiny = frame.to_ndarray(width=48, height=27, format="gray").astype("float32")
            score = 255.0 if last is None else float(np.abs(tiny - last).mean())
            if score >= 12 or t - last_t >= 45 or last is None:
                cands.append((t, score if score >= 12 else 6.0))
                images[t] = frame.to_image(width=FRAME_WIDTH,
                                           height=max(2, round(frame.height * FRAME_WIDTH / max(frame.width, 1))))
                last, last_t = tiny, t
            if time.monotonic() - reported > 15:
                reported = time.monotonic()
                progress(f"截取关键画面 {_ts(t)}" + (f" / {_ts(total)}" if total else ""))
            if len(images) > 600:    # a cap on memory: keep the strongest changes so far
                keep = set(_pick(cands, 300, total))
                cands = [c for c in cands if c[0] in keep]
                images = {k: v for k, v in images.items() if k in keep}
    out = []
    for i, t in enumerate(_pick(cands, limit, total), 1):
        name = f"{i:02d}_{int(t) // 60:02d}{int(t) % 60:02d}.jpg"
        images[t].convert("RGB").save(out_dir / name, "JPEG", quality=80)
        out.append({"file": name, "t": round(t, 1)})
    return out


def frames(url: str, opts: Options, out_dir: Path, progress: Progress, *, duration: int = 0,
           info: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Keyframes of the video at `url` (raises FetchError with a Chinese reason)."""
    if opts.frames <= 0:
        return []
    if duration and duration > opts.max_minutes * 60:
        raise FetchError(f"视频长 {_ts(duration)}，超过上限 {opts.max_minutes} 分钟，没有截画面")
    tmp = Path(tempfile.mkdtemp(prefix="aiops-frames-"))
    try:
        progress("下载画面（480p）")
        try:
            video = _download_video(url, opts, tmp, info=info)
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise FetchError(explain(exc), f"{type(exc).__name__}: {str(exc)[:300]}") from exc
        progress("截取关键画面")
        shutil.rmtree(out_dir, ignore_errors=True)
        try:
            return keyframes(video, out_dir, opts.frames, progress, duration=duration)
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001 - a codec PyAV cannot read
            raise FetchError(f"截取画面失败（{type(exc).__name__}: {str(exc)[:200]}）") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
