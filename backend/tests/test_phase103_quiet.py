"""ADR-254, second part: two minutes without a person or work it is quiet, long before it sleeps."""
from __future__ import annotations

import dataclasses

import pytest

from app.config import get_settings
from app.db import session_scope
from app.services import idle
from app.workers import queue, worker


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _look(**kw) -> idle.Look:
    return idle.Look(**{"due": False, "busy": False, "level": "standard", "person_ago": None, **kw})


def _watch(level: str = "standard") -> tuple[Clock, idle.Watch]:
    clock = Clock()
    watch = idle.Watch(clock)
    watch.see(_look(level=level))
    return clock, watch


FIELDS = {f.name for f in dataclasses.fields(idle.Level)} - {"after"}


@pytest.mark.parametrize("level", [name for name, v in idle.LEVELS.items() if v])
def test_awake_then_quiet_then_asleep(level):
    clock, w = _watch(level)
    clock.now += idle.QUIET_AFTER - 1
    assert (w.quiet, w.asleep, w.calm) == (False, False, False)
    assert w.every(1, "work") == 1
    clock.now += 1
    assert (w.quiet, w.asleep, w.calm) == (True, False, True)
    assert set(idle.QUIET) == FIELDS
    for what, seconds in idle.QUIET.items():
        assert w.every(0.1, what) == seconds
        assert w.every(1000, what) == 1000                       # never more often than awake
        assert seconds <= getattr(idle.LEVELS[level], what)      # asleep is never livelier than quiet
    clock.now += idle.LEVELS[level].after
    assert (w.quiet, w.asleep, w.calm) == (False, True, True)
    assert w.every(1, "work") == idle.LEVELS[level].work


def test_off_is_never_quiet():
    clock, w = _watch("off")
    clock.now += 1e6
    assert not w.quiet and not w.calm
    assert all(w.every(1, what) == 1 for what in idle.QUIET)


@pytest.mark.parametrize("use", [{"busy": True}, {"due": True}, {"person_ago": 0.0}])
def test_work_or_a_person_ends_it_at_once(use):
    clock, w = _watch()
    clock.now += 200
    assert w.quiet
    w.see(_look(person_ago=200.0))
    assert w.quiet
    w.see(_look(**use))
    assert not w.quiet and w.every(1, "work") == 1


def test_a_person_who_keeps_moving_never_gets_quiet(client, monkeypatch):
    """A page says at most once a minute that somebody is there. Every one of these signs has to be written, also one
    that arrives a moment early, or the workers believe the person left two minutes ago."""
    clock, api = _watch()
    monkeypatch.setattr(idle, "watch", api)
    monkeypatch.setattr(get_settings(), "background_loops", True)
    written: list[float] = []
    monkeypatch.setattr(queue, "wake_workers", lambda s: written.append(clock.now))
    other = idle.Watch(clock)   # a worker: knows only what is stored
    for gap in (0.0, 59.9, 60.1, 59.8, 60.0):
        clock.now += gap
        assert client.post("/api/v1/system/presence").status_code == 200
        clock.now += 59.0       # just before the next sign
        other.see(_look(person_ago=clock.now - written[-1]))
        assert not api.quiet and not other.quiet
        clock.now -= 59.0
    assert len(written) == 5


def test_a_person_in_the_quiet_wakes_the_workers_too(client, monkeypatch):
    clock, api = _watch()
    api.person()
    clock.now += idle.QUIET_AFTER
    assert api.quiet
    woken: list[int] = []
    monkeypatch.setattr(queue, "wake_workers", lambda s: woken.append(1))
    api.person()
    assert woken == [1] and not api.quiet
    with session_scope() as s:
        assert idle.look(s).person_ago < 60


def test_a_job_that_starts_later_is_work(client, project):
    """Nothing announces the moment it becomes due, so the workers must go on looking every second."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app.models import Job

    task = client.post("/api/v1/tasks", json={"project_id": project["id"], "title": "t"}).json()
    client.post(f"/api/v1/tasks/{task['id']}/start")
    with session_scope() as s:
        s.execute(update(Job).values(run_after=datetime.now(UTC) + timedelta(minutes=5)))
    clock, w = _watch()
    clock.now += 200
    with session_scope() as s:
        seen = w.see(idle.look(s))
    assert not seen.due and seen.busy and not w.quiet
    assert w.every(get_settings().worker_poll_seconds, "work") == get_settings().worker_poll_seconds


def test_the_page_is_told_quiet_asleep_and_awake(client, monkeypatch):
    clock, watch = _watch()
    clock.now += 200
    assert watch.quiet
    monkeypatch.setattr(idle, "watch", watch)

    def told(ws) -> tuple[bool, bool]:
        while (msg := ws.receive_json())["event_type"] != "idle":
            pass
        return msg["asleep"], msg["quiet"]

    with client.websocket_connect("/api/v1/ws/all") as ws:
        ws.send_json({"token": "test-token-123456"})
        assert told(ws) == (False, True)     # a page from before this reads only `asleep`: nothing changes for it
        clock.now += 5000
        assert told(ws) == (True, False)
        watch.used_at = clock.now
        assert told(ws) == (False, False)


def test_an_event_in_the_quiet_reaches_the_page(client, project, monkeypatch):
    watch = idle.Watch()   # on the real clock: the page's loop waits by it
    watch.see(_look())
    watch.used_at -= 200
    assert watch.quiet
    monkeypatch.setattr(idle, "watch", watch)
    # background_loops is off in tests, so the change itself does not end the quiet here
    with client.websocket_connect("/api/v1/ws/all") as ws:
        ws.send_json({"token": "test-token-123456"})
        assert ws.receive_json()["event_type"] == "idle"
        task = client.post("/api/v1/tasks", json={"project_id": project["id"], "title": "t"}).json()
        while (msg := ws.receive_json())["event_type"] in ("idle", "data.changed"):
            pass
        assert msg["task_id"] == task["id"] and watch.quiet


def test_a_worker_waits_longer_in_the_quiet(monkeypatch):
    """The worker's own loop asks the watch it feeds: awake every second, quiet every five."""
    clock, w = _watch()
    assert w.every(1, "work") == 1
    clock.now += idle.QUIET_AFTER
    assert w.every(1, "work") == 5.0 == worker.UNHEARD_SECONDS   # also right when notifications do not work
