"""ADR-254: the platform sleeps while nobody uses it, in levels, and wakes at once."""
from __future__ import annotations

import re
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from app.api import ws as ws_module
from app.config import get_settings
from app.db import session_scope
from app.models import AppSetting, Conversation, ConversationMessage
from app.services import idle, proof, runtime_settings, selfcheck
from app.workers import queue, worker

ROOT = Path(__file__).resolve().parents[2]


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _look(**kw) -> idle.Look:
    return idle.Look(**{"due": False, "busy": False, "level": "standard", "person_ago": None, **kw})


def test_it_sleeps_after_a_while_and_a_deeper_level_waits_longer():
    waits = []
    for name in ("light", "standard", "deep"):
        clock = Clock()
        w = idle.Watch(clock)
        w.see(_look(level=name))
        assert not w.asleep and w.every(1, "work") == 1   # just started: counts as used
        clock.now += idle.LEVELS[name].after
        assert w.asleep
        waits.append(w.every(1, "work"))
    assert waits == sorted(waits) and len(set(waits)) == 3 and waits[0] > 1


def test_off_never_sleeps():
    clock = Clock()
    w = idle.Watch(clock)
    w.see(_look(level="off"))
    clock.now += 1e6
    assert not w.asleep and w.every(1, "work") == 1


@pytest.mark.parametrize("use", [{"busy": True}, {"due": True}, {"person_ago": 0.0}])
def test_work_or_a_person_wakes_it(use):
    clock = Clock()
    w = idle.Watch(clock)
    w.see(_look())
    clock.now += 5000
    assert w.asleep
    w.see(_look(person_ago=4000.0))   # was here long ago: goes on sleeping
    assert w.asleep
    w.see(_look(**use))
    assert not w.asleep


def test_an_empty_platform_has_nothing_to_do(client):
    with session_scope() as s:
        seen = idle.look(s)
    assert (seen.due, seen.busy, seen.level, seen.person_ago) == (False, False, "standard", None)


def _reply(status: str, locked: datetime | None = None) -> None:
    with session_scope() as s:
        conv = Conversation(title="x", kind="question")
        s.add(conv)
        s.flush()
        s.add(ConversationMessage(conversation_id=conv.id, author="agent", status=status, locked_until=locked))


@pytest.mark.parametrize(("status", "minutes", "due"), [
    ("pending", None, True), ("pending", 5, False), ("running", 5, False), ("running", -5, True)])
def test_a_question_is_work(client, status, minutes, due):
    """What the workers skip must never be something a claim would have taken."""
    _reply(status, None if minutes is None else datetime.now(UTC) + timedelta(minutes=minutes))
    with session_scope() as s:
        seen = idle.look(s)
    assert seen.busy and seen.due is due


def test_a_started_task_is_work(client, project):
    task = client.post("/api/v1/tasks", json={"project_id": project["id"], "title": "t"}).json()
    with session_scope() as s:
        assert not idle.look(s).busy   # a draft waits for a person
    client.post(f"/api/v1/tasks/{task['id']}/start")
    with session_scope() as s:
        seen = idle.look(s)
    assert seen.due and seen.busy


def test_the_level_is_a_setting(client):
    assert client.get("/api/v1/settings").json()["editable"]["idle_sleep"]["value"] == "standard"
    assert client.patch("/api/v1/settings", json={"idle_sleep": "deep"}).status_code == 200
    with session_scope() as s:
        assert idle.look(s).level == "deep"
    assert client.patch("/api/v1/settings", json={"idle_sleep": "coma"}).status_code == 422
    with session_scope() as s:   # a value from another version must not stop the workers
        s.get(AppSetting, "idle_sleep").value = "coma"
    with session_scope() as s:
        assert idle.look(s).level == "standard"
        assert runtime_settings.get(s, "idle_sleep") == "standard"


def test_a_person_at_the_page_wakes_api_and_workers(client, monkeypatch):
    clock = Clock()
    watch = idle.Watch(clock)
    watch.see(_look())
    clock.now += 5000
    monkeypatch.setattr(idle, "watch", watch)
    monkeypatch.setattr(get_settings(), "background_loops", True)
    woken = []
    monkeypatch.setattr(queue, "wake_workers", lambda s: woken.append(1))
    assert watch.asleep
    client.get("/api/v1/dashboard")   # an open page reading by itself is nobody
    client.post("/api/v1/client-errors", json={})
    assert watch.asleep and not woken
    assert client.post("/api/v1/system/presence").json() == {"asleep": False}
    assert not watch.asleep and woken == [1]
    with session_scope() as s:
        assert idle.look(s).person_ago < 60
    client.post("/api/v1/system/presence")
    assert woken == [1]   # written at most once a minute


def test_a_sleeping_worker_hears_a_new_job_at_once(client):
    waker = worker._Waker()
    stop = threading.Event()
    waker.wait(stop, 0.01)   # starts listening
    took: list[float] = []

    def sleep() -> None:
        t = time.monotonic()
        waker.wait(stop, 60)
        took.append(time.monotonic() - t)

    th = threading.Thread(target=sleep)
    th.start()
    time.sleep(1.2)
    with session_scope() as s:
        queue.wake_workers(s)
    th.join(5)
    assert took and took[0] < 4
    th = threading.Thread(target=sleep)   # and `docker stop` does not wait for the end of the sleep
    th.start()
    time.sleep(0.2)
    stop.set()
    th.join(5)
    assert len(took) == 2 and took[1] < 4
    waker.close()


def test_clocks_in_the_settings_table_do_not_reload_the_pages(client):
    before = ws_module.fingerprints()
    with session_scope() as s:
        selfcheck.worker_seen(s, "w1")
        s.add(AppSetting(key=proof.AGENTS_KEY, value={"pc": {"last_seen": "now"}}, updated_by="ci-agent"))
        s.add(AppSetting(key=idle.SEEN_KEY, value=True, updated_by="system"))
    assert ws_module.fingerprints() == before
    client.patch("/api/v1/settings", json={"idle_sleep": "light"})
    assert ws_module.fingerprints() != before


def test_the_page_is_told_when_the_platform_sleeps_and_wakes(client, monkeypatch):
    clock = Clock()
    watch = idle.Watch(clock)
    watch.see(_look())
    clock.now += 5000
    monkeypatch.setattr(idle, "watch", watch)
    with client.websocket_connect("/api/v1/ws/all") as ws:
        ws.send_json({"token": "test-token-123456"})
        first = ws.receive_json()
        assert (first["event_type"], first["asleep"]) == ("idle", True)
        watch.used_at = clock.now
        while (msg := ws.receive_json())["event_type"] != "idle":
            pass
        assert msg["asleep"] is False


def test_the_checks_somebody_waits_for_keep_their_minute():
    names = {name for name, _ in worker.MINUTE_CHECKS}
    assert worker.ALWAYS <= names and "started scheduled tasks" in worker.ALWAYS


def test_the_health_check_is_light():
    """It started a Python that compiled the standard library, every ten seconds: 16% of a core (Dec 23)."""
    compose = (ROOT / "docker-compose.yml").read_text()
    api = compose[compose.index("\n  api:"):compose.index("\n  worker:")]
    assert "urllib" not in api and re.search(r"interval: 30s", api)
    assert "compileall -q -x" in (ROOT / "backend/Dockerfile").read_text()


def test_the_health_check_line_really_works(tmp_path):
    import socket
    import subprocess
    import sys

    import yaml

    test = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["api"]["healthcheck"]["test"]
    for status, ok in (("200 OK", True), ("500 Internal Server Error", False)):
        with socket.create_server(("127.0.0.1", 0)) as srv:
            port = srv.getsockname()[1]

            def answer(line: str = status) -> None:
                c, _ = srv.accept()
                assert c.recv(200).startswith(b"GET /api/v1/health HTTP/1.0\r\n\r\n")
                c.sendall(f"HTTP/1.1 {line}\r\n\r\n".encode())
                c.close()

            th = threading.Thread(target=answer)
            th.start()
            args = [sys.executable, *test[2:-1], test[-1].replace("8000", str(port))]
            assert (subprocess.run(args, capture_output=True, timeout=30).returncode == 0) is ok
            th.join(5)


def test_the_look_is_one_cheap_statement(client):
    with session_scope() as s:
        plan = "\n".join(r[0] for r in s.execute(text("EXPLAIN " + idle.LOOK.text)))
    assert "task_events" not in plan


@pytest.mark.parametrize("turn", [1, 2])
def test_no_test_inherits_a_sleeping_platform(client, turn):
    """A slow run of the whole suite went red: a test had left the api's watch at a level that sleeps."""
    assert not idle.watch.asleep
    idle.watch.level, idle.watch.used_at = "deep", idle.watch.used_at - 5000   # what the first turn leaves behind
    assert idle.watch.asleep
