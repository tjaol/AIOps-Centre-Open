"""Version 12: fixes from the review of versions 6–11 (local model timeouts and bad answers)."""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.adapters.base import AdapterError
from app.adapters.local_llm import LocalModelAdapter, _Workspace


class SlowOrBroken(BaseHTTPRequestHandler):
    mode = "slow"

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers["Content-Length"]))
        if SlowOrBroken.mode == "slow":
            time.sleep(5)
        body = b"<html>not json</html>" if SlowOrBroken.mode == "html" else b"[1, 2]"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def endpoint():
    server = HTTPServer(("127.0.0.1", 0), SlowOrBroken)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


async def _run(adapter, tmp_path, cancel_after=None):
    sid = await adapter.start_run(run_id="1", role="developer", workspace=str(tmp_path), instructions="",
                                  context={"task": {"title": "t"}})
    events = []

    async def consume():
        async for e in adapter.stream_events(sid):
            events.append(e)

    task = asyncio.create_task(consume())
    if cancel_after is not None:
        await asyncio.sleep(cancel_after)
        await adapter.cancel_run(sid)
    await asyncio.wait_for(task, 10)
    return events


def test_cancel_interrupts_a_slow_model_call(endpoint, tmp_path):
    SlowOrBroken.mode = "slow"
    started = time.monotonic()
    events = asyncio.run(_run(LocalModelAdapter({"model": "m", "base_url": endpoint}), tmp_path, cancel_after=0.3))
    assert time.monotonic() - started < 3  # did not wait for the 5 s answer, nor for the thread at shutdown
    assert any(e.get("text") == "cancelled by platform" for e in events)


def test_run_timeout_does_not_wait_for_the_model(endpoint, tmp_path):
    SlowOrBroken.mode = "slow"

    async def bounded():
        await asyncio.wait_for(_run(LocalModelAdapter({"model": "m", "base_url": endpoint}), tmp_path), 0.3)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(bounded())
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("mode", ["html", "list"])
def test_bad_answers_are_adapter_errors(endpoint, tmp_path, mode):
    SlowOrBroken.mode = mode
    with pytest.raises(AdapterError):
        asyncio.run(_run(LocalModelAdapter({"model": "m", "base_url": endpoint}), tmp_path))


def test_reads_are_bounded(tmp_path):
    (tmp_path / "big.txt").write_bytes(b"a" * 300_000)
    assert len(_Workspace(str(tmp_path)).read("big.txt")) == 100_000
