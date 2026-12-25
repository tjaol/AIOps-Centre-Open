"""AI Ops Centre: download an Ollama model without `ollama pull` (ADR-209).

On some networks Ollama's own download stalls (its storage host times out over IPv6, one connection crawls). This
fetches the same files over IPv4, several ranges at a time, resumes what is already there, checks every sha256 and
writes the manifest where Ollama looks for it. Standard library only (macOS / Linux python3).

    python3 fetch.py qwen3-vl:8b-instruct-q8_0 [MODELS_DIR]
Progress goes to stdout ("fetched 1234 / 9900 MB"); exit 0 when the model is complete.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time
import urllib.request

REGISTRY = "https://registry.ollama.ai"
PARTS = 12
ACCEPT = "application/vnd.docker.distribution.manifest.v2+json"

_getaddrinfo = socket.getaddrinfo


def _ipv4_only(host, port, family=0, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
    try:
        return _getaddrinfo(host, port, socket.AF_INET, *args, **kwargs)
    except OSError:
        return _getaddrinfo(host, port, family, *args, **kwargs)


socket.getaddrinfo = _ipv4_only   # IPv4 first: the storage host's IPv6 address times out on some networks


def _get(url: str, headers: dict | None = None, timeout: float = 60):  # noqa: ANN202
    req = urllib.request.Request(url, headers={"User-Agent": "aiops-vl-fetch/1", **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)   # noqa: S310 - the Ollama registry


def _size(url: str) -> tuple[str, int]:
    """(final URL after redirects, length)."""
    with _get(url, {"Range": "bytes=0-0"}) as res:
        total = res.headers.get("Content-Range", "").rpartition("/")[2]
        return res.geturl(), int(total) if total.isdigit() else int(res.headers.get("Content-Length") or 0)


def _part(url: str, path: str, start: int, end: int, done: list[int], lock: threading.Lock) -> None:
    for attempt in range(30):
        have = os.path.getsize(path) if os.path.exists(path) else 0
        if start + have > end:
            return
        try:
            with _get(url, {"Range": f"bytes={start + have}-{end}"}, timeout=60) as res, open(path, "ab") as f:
                while True:
                    chunk = res.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    with lock:
                        done[0] += len(chunk)
            if os.path.getsize(path) >= end - start + 1:
                return
        except OSError:
            time.sleep(min(30, 2 + attempt * 2))
    raise OSError(f"part {start}-{end} kept failing")


def blob(name: str, digest: str, blobs: str, report) -> None:  # noqa: ANN001
    final = os.path.join(blobs, digest.replace(":", "-"))
    want = digest.partition(":")[2]
    if os.path.exists(final) and _sha(final) == want:
        return
    url, total = _size(f"{REGISTRY}/v2/library/{name}/blobs/{digest}")   # the signed storage URL
    step = max(1, -(-total // PARTS))
    ranges = [(i, min(i + step, total) - 1) for i in range(0, total, step)]
    tmp = final + ".aiops"
    done = [sum(min(os.path.getsize(f"{tmp}.{n}"), e - s + 1) for n, (s, e) in enumerate(ranges)
                if os.path.exists(f"{tmp}.{n}"))]
    lock = threading.Lock()
    errors: list[str] = []

    def run(n: int, s: int, e: int) -> None:
        try:
            _part(url, f"{tmp}.{n}", s, e, done, lock)
        except OSError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=run, args=(n, s, e), daemon=True) for n, (s, e) in enumerate(ranges)]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):
        time.sleep(15)
        report(done[0], total, digest)
    if errors:
        raise OSError(errors[0])
    h = hashlib.sha256()
    with open(tmp, "wb") as out:
        for n, (s, e) in enumerate(ranges):
            with open(f"{tmp}.{n}", "rb") as f:
                left = e - s + 1
                while left > 0:   # a part that got a few bytes too many is cut to its range
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    left -= len(chunk)
    if h.hexdigest() != want:
        for n in range(len(ranges)):
            os.remove(f"{tmp}.{n}")
        os.remove(tmp)
        raise OSError(f"{digest}: sha256 does not match, the parts were removed; run again")
    os.replace(tmp, final)
    for n in range(len(ranges)):
        os.remove(f"{tmp}.{n}")


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(model: str, models: str) -> None:
    name, _, tag = model.partition(":")
    tag = tag or "latest"
    with _get(f"{REGISTRY}/v2/library/{name}/manifests/{tag}", {"Accept": ACCEPT}) as res:
        manifest = res.read()
    spec = json.loads(manifest)
    layers = [spec["config"], *spec["layers"]]
    blobs = os.path.join(models, "blobs")
    os.makedirs(blobs, exist_ok=True)
    grand = sum(int(x.get("size") or 0) for x in layers)
    finished = [0]

    def report(done: int, total: int, digest: str) -> None:
        print(f"fetched {(finished[0] + done) >> 20} / {grand >> 20} MB", flush=True)

    for layer in layers:
        blob(name, layer["digest"], blobs, report)
        finished[0] += int(layer.get("size") or 0)
    where = os.path.join(models, "manifests", "registry.ollama.ai", "library", name)
    os.makedirs(where, exist_ok=True)
    with open(os.path.join(where, tag), "wb") as f:
        f.write(manifest)
    print(f"fetched {grand >> 20} / {grand >> 20} MB: {model} complete", flush=True)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else
         os.environ.get("OLLAMA_MODELS") or os.path.expanduser("~/.ollama/models"))
