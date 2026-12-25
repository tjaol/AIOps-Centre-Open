"""AI Ops Centre: describe a video's keyframes with the local vision model (ADR-209).

Runs on the GPU machine (any python3, standard library only):  python3 describe.py JOB_DIR

JOB_DIR holds job.json ({title, port, batch, frames: [{file, t, said}]}) and the JPEG files. The frames go to the
vision server started by vl.sh (OpenAI-compatible, 127.0.0.1 only) a few at a time, in order, with what is said
around each one. Prints one JSON object: {"items": [{"t", "text"}], "overview": "...", "seconds": n}.
Progress goes to stderr.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.request

SYSTEM = ("你是看视频画面的助手。用户给你同一个视频里按时间排好的几张关键画面，每张前面有它的时间和这时视频里说的话。"
          "逐张用中文描述你真正看到的：场景和人物，人在做什么动作，屏幕上的文字、图表、代码、界面或产品，"
          "和上一张相比发生了什么变化。看不清就说看不清，不要编造画面里没有的东西。")


def _ts(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def _post(port: int, body: dict, timeout: float = 300) -> str:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:   # noqa: S310 - our own local server
        data = json.loads(res.read().decode())
    return str(data["choices"][0]["message"]["content"] or "")


def _touch(job: str) -> None:
    used = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(job))), "last_used")
    try:
        with open(used, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


_LINE = re.compile(r"^\s*[\-*]?\s*\[?((?:\d+:)?\d{1,2}:\d{2})\]?\s*[：:\-]?\s*(.+)$")


def parse(text: str, batch: list[dict]) -> list[dict]:
    """The model's lines "[mm:ss] ..." matched to the frames of the batch (in order when the times are off)."""
    lines = [m for m in (_LINE.match(ln) for ln in text.splitlines()) if m]
    if len(lines) >= len(batch):
        return [{"t": f["t"], "text": m.group(2).strip()[:600]} for f, m in zip(batch, lines)]  # noqa: B905
    body = " ".join(text.split())[:600 * len(batch)]
    return [{"t": batch[0]["t"], "text": body}] if body else []


def main(job: str) -> None:
    with open(os.path.join(job, "job.json"), encoding="utf-8") as f:
        spec = json.load(f)
    port, size = int(spec.get("port") or 8011), max(1, int(spec.get("batch") or 4))
    frames = spec.get("frames") or []
    open(os.path.join(job, "running"), "w").close()
    started = time.time()
    items: list[dict] = []
    try:
        for i in range(0, len(frames), size):
            batch = frames[i:i + size]
            content: list[dict] = [{"type": "text", "text": f"视频《{spec.get('title') or ''}》的第 {i + 1}–"
                                                            f"{i + len(batch)} 张关键画面（共 {len(frames)} 张）。"}]
            for fr in batch:
                with open(os.path.join(job, fr["file"]), "rb") as img:
                    b64 = base64.b64encode(img.read()).decode()
                said = (fr.get("said") or "").strip()
                content.append({"type": "text", "text": f"[{_ts(fr['t'])}]" + (f" 这时视频里说：{said[:300]}" if said
                                                                               else " （这时没有字幕）")})
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            content.append({"type": "text", "text": "逐张描述，每张一行，以它的时间开头，例如 [03:15] ……"})
            messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]
            text = _post(port, {"model": "aiops-vl", "temperature": 0.2, "max_tokens": 300 * len(batch) + 200,
                                "messages": messages})
            items += parse(text, batch)
            _touch(job)
            print(f"described {min(i + size, len(frames))}/{len(frames)}", file=sys.stderr, flush=True)
        overview = ""
        if items:
            lines = "\n".join(f"[{_ts(x['t'])}] {x['text']}" for x in items)[:12000]
            overview = _post(port, {"model": "aiops-vl", "temperature": 0.2, "max_tokens": 500, "messages": [
                {"role": "system", "content": "你根据一个视频按时间排好的画面描述，用中文概括画面。"},
                {"role": "user", "content": f"视频《{spec.get('title') or ''}》的画面描述：\n{lines}\n\n用 3–5 句话说："
                                            "画面整体在展示什么，主要的人和动作，出现过哪些关键的文字、图表或产品，"
                                            "画面传达了哪些字幕里没说的信息。"}]}).strip()
            _touch(job)
    finally:
        try:
            os.remove(os.path.join(job, "running"))
        except OSError:
            pass
    print(json.dumps({"items": items, "overview": overview[:3000], "seconds": round(time.time() - started)},
                     ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1])
