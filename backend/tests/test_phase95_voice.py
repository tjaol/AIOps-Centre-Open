"""Version 95: voice input of the browser extension, recognised on this computer (ADR-241)."""

import hashlib
import io
import threading
import time
import wave
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import numpy as np
import pytest

from app.services import video_fetch, voice
from app.services.errors import DomainError
from tests.test_phase94_extension import API, _connect


@pytest.mark.parametrize("said, meant", [
    ("嗯，那个那个，我想问一下，这个办法，呃，能不能用？", "我想问一下，这个办法，能不能用？"),
    ("呃这个这个网页说的，额，靠谱吗？", "这个网页说的，靠谱吗？"),
    ("我我我想要那那个工具，嗯。", "我想要那个工具。"),
    ("告诉我我该怎么做，额外的费用是多少？", "告诉我我该怎么做，额外的费用是多少？"),
    ("我要那个，谢谢，看看研究研究。", "我要那个，谢谢，看看研究研究。"),
    ("Um, so I I want to know, uh, whether the the idea works.", "So I want to know, whether the idea works."),
    ("嗯，那个那个我想问一下。", "我想问一下。"),
    ("What it is, I'm sure you know. The summer umbrella.", "What it is, I'm sure you know. The summer umbrella."),
    ("嗯。", ""), ("Uh.", ""), ("", ""),
])
def test_what_was_said_is_tidied_and_never_reworded(said, meant):
    assert voice.tidy(said) == meant


def _wav(seconds: float, rate: int = 44_100) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0\0\0" * int(seconds * rate))
    return out.getvalue()


def test_a_recording_is_read_with_the_locked_libraries(tmp_path):
    sound = voice.samples(io.BytesIO(_wav(2)))
    assert sound.dtype == np.float32 and abs(sound.size - 32_000) < 100
    assert voice.samples(io.BytesIO(_wav(9)), max_seconds=3).size < 4 * voice.RATE
    # videos without subtitles go the same way: faster-whisper's own reader fails on PyAV 19
    (tmp_path / "a.wav").write_bytes(_wav(1))
    assert voice.samples(str(tmp_path / "a.wav")).size > 15_000


def test_a_video_is_transcribed_from_the_decoded_sound(tmp_path, monkeypatch):
    import faster_whisper

    got = []

    class Model:
        def __init__(self, *_a, **_k): ...

        def transcribe(self, sound, **_k):
            got.append(sound)
            return [SimpleNamespace(start=0.0, end=1.0, text="你好")], SimpleNamespace(duration=1, language="zh")

    monkeypatch.setattr(faster_whisper, "WhisperModel", Model)
    monkeypatch.setattr(video_fetch, "model_dir", lambda *_a: "")
    (tmp_path / "a.wav").write_bytes(_wav(1))
    text, lang = video_fetch.transcribe(tmp_path / "a.wav", video_fetch.Options(), lambda _s: None, chinese_hint=True,
                                        duration=1)
    assert "你好" in text and lang == "zh" and got[0].size > 15_000


@pytest.fixture
def model(monkeypatch, tmp_path):
    """The model's files on a web server of our own, and a recogniser that only says what it was given."""
    data = {"tokens.txt": b"t" * 1000, "model.int8.onnx": bytes(range(256)) * 4000}
    site = SimpleNamespace(data=dict(data), asked=[], cut=0)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            name = self.path.rsplit("/", 1)[1]
            start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
            site.asked.append((name, start))
            body = site.data[name][start:]
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if site.cut and name.startswith("model"):
                body, site.cut = body[:site.cut], 0
            self.wfile.write(body)

        def log_message(self, *_a): ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=partial(server.serve_forever, 0.05), daemon=True).start()
    monkeypatch.setattr(video_fetch, "HF_ENDPOINTS", (f"http://127.0.0.1:{server.server_port}",))
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.setattr(voice, "FILES", {k: (len(v), hashlib.sha256(v).hexdigest()) for k, v in data.items()})
    monkeypatch.setattr(voice, "TOTAL", sum(map(len, data.values())))
    monkeypatch.setattr(voice, "_dir", lambda: tmp_path / "voice")
    monkeypatch.setattr(voice, "_state", {"running": False, "done": 0, "error": ""})
    words = {"zh": "嗯，你好。", "en": "um, hello."}
    monkeypatch.setattr(voice, "_recognizer", lambda lang: SimpleNamespace(
        create_stream=lambda: SimpleNamespace(accept_waveform=lambda *_a: None,
                                              result=SimpleNamespace(text=words[lang])),
        decode_stream=lambda _s: None))
    yield site
    server.shutdown()
    server.server_close()


def _settled() -> dict:
    for _ in range(200):
        if (got := voice.status())["state"] != "preparing":
            return got
        time.sleep(0.02)
    raise AssertionError("still preparing")


def test_the_first_press_downloads_the_model_once(client, model, monkeypatch):
    ext = _connect(client)
    assert client.get(f"{API}/ext/voice", headers=ext).json()["state"] == "missing"
    early = client.post(f"{API}/ext/voice/text", files={"file": ("v.webm", _wav(1))}, headers=ext)
    assert early.status_code == 409
    assert client.post(f"{API}/ext/voice", json={"lang": "zh"}, headers=ext).status_code == 200
    assert _settled() == {"state": "ready", "done": voice.TOTAL, "total": voice.TOTAL, "error": ""}
    asked = len(model.asked)
    voice.prepare("zh")
    assert _settled()["state"] == "ready" and len(model.asked) == asked

    def said(lang):
        return client.post(f"{API}/ext/voice/text", files={"file": ("v.webm", _wav(1))}, data={"lang": lang},
                           headers=ext)

    assert "没听到说话" in said("zh").json()["detail"]   # silence: the model is not even asked
    monkeypatch.setattr("faster_whisper.vad.get_speech_timestamps", lambda *_a: [{"start": 0, "end": 9}] * 2)
    assert said("zh").json() == {"text": "你好。你好。"}
    assert said("en").json() == {"text": "Hello. hello."}
    assert said("fr").status_code == 422
    bad = client.post(f"{API}/ext/voice/text", files={"file": ("v.webm", b"no sound")}, headers=ext)
    assert bad.status_code == 400 and "读不了" in bad.json()["detail"]
    assert client.get(f"{API}/ext/voice", headers={"Authorization": ""}).status_code == 401


def test_a_cut_download_goes_on_where_it_stopped(model):
    model.cut = 300_000
    voice.prepare("zh")
    assert _settled()["state"] == "ready"
    starts = [start for name, start in model.asked if name.startswith("model")]
    assert starts[0] == 0 and starts[1] == 300_000


def test_a_file_that_is_not_the_model_is_refused(model):
    model.data["model.int8.onnx"] = b"x" * len(model.data["model.int8.onnx"])
    voice.prepare("zh")
    got = _settled()
    assert got["state"] == "failed" and "没下载完" in got["error"]
    assert not (voice._dir() / "model.int8.onnx").exists()
    with pytest.raises(DomainError):
        voice.transcribe(_wav(1), "zh")
