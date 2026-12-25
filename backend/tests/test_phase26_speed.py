"""Version 26: faster lists and instant job pickup (ADR-055)."""

import threading
import time

from sqlalchemy import event

from app.db import get_engine, session_scope
from app.services.redact import redact_text
from app.workers import queue
from app.workers.worker import _Waker
from tests.conftest import drain

API = "/api/v1"


def _new(client, project, title, **extra):
    body = {"project_id": project["id"], "title": title, "acceptance_criteria": ["x"],
            "developer_agent_id": "claude-01", "reviewer_agent_id": "codex-01",
            "metadata_json": {"mock_scenario": "reject_once"}, **extra}
    r = client.post(f"{API}/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


class _Count:
    """Queries the request makes. The app's background loops (terminal hub, brainstorm / task machine work, every
    0.5-2 s) query the same engine from asyncio's executor threads; one landing inside the counted request made
    this test red on a busy CI machine (9 > 8, PR 127, run 49235233829). Those threads are not counted."""

    def __init__(self):
        self.n = 0

    def __call__(self, *args, **kwargs):
        if not threading.current_thread().name.startswith(("asyncio_", "local-folders")):
            self.n += 1


def test_task_list_matches_single_gets_with_few_queries(client, project):
    a = _new(client, project, "a")
    b = _new(client, project, "b", depends_on=[a])
    _new(client, project, "c", depends_on=[a, b], developer_agent_id="codex-01", reviewer_agent_id="claude-01")
    client.post(f"{API}/tasks/{a}/start")
    drain()
    singles = {tid: client.get(f"{API}/tasks/{tid}").json() for tid in (1, 2, 3)}

    count = _Count()
    event.listen(get_engine(), "before_cursor_execute", count)
    try:
        listed = client.get(f"{API}/tasks").json()
    finally:
        event.remove(get_engine(), "before_cursor_execute", count)
    assert {t["id"]: {**t, "depends_on": sorted(t["depends_on"])} for t in listed} == {
        tid: {**t, "depends_on": sorted(t["depends_on"])} for tid, t in singles.items()}
    assert listed[0]["developer_agent_id"] and listed[2]["depends_on"]
    # Auth + tasks + assignments + dependencies: does not grow with the number of tasks.
    assert 3 <= count.n <= 8, count.n


def test_review_list_matches_single_gets(client, project):
    tid = _new(client, project, "r")
    client.post(f"{API}/tasks/{tid}/start")
    drain()
    listed = client.get(f"{API}/reviews").json()
    assert len(listed) == 2 and any(r["findings"] for r in listed)
    for r in listed:
        assert r == client.get(f"{API}/reviews/{r['id']}").json()


def test_enqueue_wakes_an_idle_worker_at_once():
    waker = _Waker()
    stopping = threading.Event()
    try:
        assert waker._connect() is not None
        woke = []

        def wait():
            t0 = time.monotonic()
            waker.wait(stopping, 10)
            woke.append(time.monotonic() - t0)

        th = threading.Thread(target=wait)
        th.start()
        time.sleep(0.3)
        with session_scope() as s:
            queue.wake_workers(s)
        th.join(5)
        assert woke and woke[0] < 3, woke
    finally:
        waker.close()


def test_waker_falls_back_to_polling_without_a_database(monkeypatch):
    from app.workers import worker

    monkeypatch.setattr(worker.psycopg, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    waker = _Waker()
    t0 = time.monotonic()
    waker.wait(threading.Event(), 0.2)
    assert 0.15 < time.monotonic() - t0 < 2 and waker.conn is None


def test_second_claude_window_token_is_redacted(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_B", "b-window-secret-value-123")
    assert "b-window-secret-value-123" not in redact_text("token b-window-secret-value-123 here")
