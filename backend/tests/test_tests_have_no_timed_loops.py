"""The api's timed background loops stay off in tests (Settings.background_loops, docs/lessons 10j).

`with TestClient(app)` runs the app's lifespan, which started the video vision loop (first run after 30 s) and the
machine booking monitor (every 60 s). A test that took longer than that on a busy CI machine had its own video
claimed by the loop: video_vision.run_once() returned False (PR 133, run 49567867995, Dec 15).
"""
import asyncio

from fastapi.testclient import TestClient


async def _loops() -> list[str]:
    return sorted(f"{t.get_coro().cr_code.co_filename.rsplit('/', 1)[-1]}:{t.get_coro().__qualname__}"
                  for t in asyncio.all_tasks() if hasattr(t.get_coro(), "cr_code"))


TIMED = ("bookings.py:monitor_forever", "cpuwatch.py:forever", "idle.py:forever",
         "release_check.py:forever", "video_vision.py:forever")


def test_the_timed_loops_do_not_run_in_tests(client):
    running = client.portal.call(_loops)
    assert not [t for t in running if t in TIMED], running


def test_the_timed_loops_run_in_the_real_app(monkeypatch):
    from app.config import get_settings
    from app.main import app

    monkeypatch.setattr(get_settings(), "background_loops", True)
    with TestClient(app) as c:
        running = c.portal.call(_loops)
    assert all(t in running for t in TIMED), running
