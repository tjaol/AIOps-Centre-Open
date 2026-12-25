"""ADR-251, third walk through the platform's logic: one thing that hangs or waits must not stop the rest, and a
stopped task always has a way on."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.db import get_engine, session_scope
from app.models import AgentRun, Job, Project, Task, VideoNote
from app.services import drain as drain_svc
from app.services import gitrepo, tasks, videos
from app.services import task_machines as tm
from app.services.errors import DomainError
from app.workers import queue, worker
from app.workflows import agent_run, pipeline
from tests.conftest import drain, jobs_due
from tests.test_phase79_task_machines import _machine, _open_and_attach, _run_agent, _task, _task_row
from tests.test_phase92_chat_work import _ask, _say

API = "/api/v1"


# --------------------------------------------------------------------------- 1. a second delivery from one chat


def _deliver(client, cid, title) -> int:
    r = client.post(f"{API}/conversations/{cid}/deliver", json={"title": title})
    assert r.status_code == 201, r.text
    with session_scope() as s:
        return s.query(Task).order_by(Task.id.desc()).first().id


def test_a_second_delivery_is_reviewed_with_what_the_first_one_never_merged(client, project):
    c = _ask(client, project, "第一批", mode="accept_edits")
    drain()
    first = _deliver(client, c["id"], "第一批")
    client.post(f"{API}/tasks/{first}/cancel")   # the owner did not want it
    with session_scope() as s:
        start = s.get(Task, first).metadata_json["chat_base"]
    _say(client, c["id"], "第二批")
    drain()
    second = _deliver(client, c["id"], "第二批")
    with session_scope() as s:
        meta = s.get(Task, second).metadata_json
    assert meta["chat_base"] == start   # merging the second brings the first: the reviewer sees both
    patch = gitrepo.diff(project["id"], meta["chat_base"], meta["chat_commit"])
    assert "第一批" in patch and "第二批" in patch


def test_after_the_first_delivery_was_merged_only_the_new_part_is_reviewed(client, project):
    c = _ask(client, project, "第一批", mode="accept_edits")
    drain()
    first = _deliver(client, c["id"], "第一批")
    with session_scope() as s:
        merged = s.get(Task, first).metadata_json["chat_commit"]
        p = s.get(Project, project["id"])
        s.expunge(p)
    gitrepo.merge_branch(p, merged, "merge the first")
    _say(client, c["id"], "第二批")
    drain()
    second = _deliver(client, c["id"], "第二批")
    with session_scope() as s:
        assert s.get(Task, second).metadata_json["chat_base"] == merged


# --------------------------------------------------------------------------- 2. pause and resume


def _machines_done(client, project) -> int:
    tid = _task(client, project, [_machine()])
    [sid] = _open_and_attach(tid)
    _run_agent(sid)
    with session_scope() as s:
        assert tm.check(s) == [tid]   # the finish job is queued now
    return tid


def _resume(client, tid) -> None:
    r = client.post(f"{API}/tasks/{tid}/resume")
    assert r.status_code == 200, r.text
    drain()
    assert _task_row(tid)[0] == "awaiting_approval"


def test_paused_while_the_machine_report_waits_for_a_worker(client, project):
    tid = _machines_done(client, project)
    client.post(f"{API}/tasks/{tid}/pause")
    drain()
    _resume(client, tid)


def test_paused_when_a_worker_already_took_the_machine_report(client, project):
    tid = _machines_done(client, project)
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "w1")
        s.expunge(job)
    client.post(f"{API}/tasks/{tid}/pause")
    pipeline.execute_job(job)
    with session_scope() as s:
        queue.finish(s, job.id, "done", worker_id="w1")
    assert _task_row(tid)[2]["paused_resume"]["payload"]["mode"] == "finish"
    _resume(client, tid)


def test_paused_while_the_machine_report_is_written(client, project, monkeypatch):
    tid = _machines_done(client, project)
    real = gitrepo.create_worktree

    def pause_now(*a, **k):
        client.post(f"{API}/tasks/{tid}/pause")
        monkeypatch.setattr(gitrepo, "create_worktree", real)
        return real(*a, **k)

    monkeypatch.setattr(gitrepo, "create_worktree", pause_now)
    drain()
    assert _task_row(tid)[2]["paused_resume"]["kind"] == "review"
    _resume(client, tid)


def test_paused_after_a_worker_took_the_first_step(client, project):
    """paused_from is "queued" then: the step the job left behind was ignored and the task waited for ever."""
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t",
                                          "metadata_json": {"mock_scenario": "pass"}})
    tid = r.json()["id"]
    client.post(f"{API}/tasks/{tid}/start")
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "w1")
        s.expunge(job)
    client.post(f"{API}/tasks/{tid}/pause")
    pipeline.execute_job(job)
    with session_scope() as s:
        queue.finish(s, job.id, "done", worker_id="w1")
    _resume(client, tid)


@pytest.mark.parametrize("reviewed", [False, True])
def test_a_paused_task_whose_job_is_gone_goes_on_from_the_record(client, project, reviewed):
    tid = _task(client, project, [])
    assert _task_row(tid)[0] == "awaiting_approval"
    with session_scope() as s:   # as left by a job given up while the task was paused
        t = s.get(Task, tid)
        t.state = "paused"
        t.metadata_json = {**t.metadata_json, "paused_from": "reviewing" if reviewed else "running"}
        for a in s.execute(text("select id from approvals where task_id=:t"), {"t": tid}).scalars():
            s.execute(text("update approvals set status='superseded' where id=:a"), {"a": a})
        before = s.query(AgentRun).filter_by(task_id=tid, role="developer").count()
    _resume(client, tid)
    with session_scope() as s:   # the finished code is reviewed again, not written again
        assert s.query(AgentRun).filter_by(task_id=tid, role="developer").count() == before


def test_resume_still_waits_for_a_run_that_is_stopping(client, project):
    tid = _task(client, project, [])
    with session_scope() as s:
        t = s.get(Task, tid)
        t.state = "paused"
        t.metadata_json = {**t.metadata_json, "paused_from": "running"}
        s.query(AgentRun).filter_by(task_id=tid, role="developer").first().status = "running"
    r = client.post(f"{API}/tasks/{tid}/resume")
    assert r.status_code == 409 and "still_stopping" in r.text


# --------------------------------------------------------------------------- 3. no network under the start lock


def test_a_slow_fetch_does_not_hold_up_other_agents(client, project, monkeypatch):
    free = []

    def look(real):
        def call(project):
            with get_engine().connect() as c:   # what every other agent start needs, and the task's row (取消)
                c.execute(text("SET lock_timeout = '500ms'"))
                free.append(c.execute(text("SELECT pg_try_advisory_xact_lock(3, 0)")).scalar())
                c.execute(text("SELECT id FROM tasks FOR UPDATE")).all()
                c.rollback()
            return real(project)
        return call

    monkeypatch.setattr(gitrepo, "ensure_repo", look(gitrepo.ensure_repo))
    monkeypatch.setattr(gitrepo, "sync_default_branch", look(gitrepo.sync_default_branch))
    monkeypatch.setattr("app.workflows.develop._pr_delivery", lambda p: True)
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"})
    client.post(f"{API}/tasks/{r.json()['id']}/start")
    with session_scope() as s:
        jobs_due(s)
        job = queue.claim(s, "w1")
        s.expunge(job)
    pipeline.execute_job(job)
    assert len(free) >= 2 and all(free)


# --------------------------------------------------------------------------- 4. and 5. the workers


def test_checks_run_while_the_worker_is_busy(client, project, monkeypatch):
    r = client.post(f"{API}/tasks", json={"project_id": project["id"], "title": "t"})
    client.post(f"{API}/tasks/{r.json()['id']}/start")
    with session_scope() as s:   # a job of a worker that died
        jobs_due(s)
        job = queue.claim(s, "dead")
        job.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        jid = job.id
    monkeypatch.setattr(worker, "HOUSEKEEPING_SECONDS", 0.05)
    stopping = threading.Event()
    keeper = worker._Housekeeper("w1", stopping)
    keeper.start()   # nobody runs jobs here: every worker is busy
    try:
        deadline = time.monotonic() + 20
        status = ""
        while status != "queued" and time.monotonic() < deadline:
            time.sleep(0.05)
            with session_scope() as s:
                status = s.get(Job, jid).status
    finally:
        stopping.set()
        keeper.join(20)
    assert status == "queued" and not keeper.is_alive()


def test_one_failing_check_does_not_stop_the_others(monkeypatch):
    ran = []
    worker._tick("broken", lambda: 1 / 0)
    worker._tick("fine", lambda: ran.append(1))
    assert ran == [1]
    assert all(callable(check) for _, check in worker.MINUTE_CHECKS)


def test_every_minute_check_works_on_an_empty_platform():
    for _, check in worker.MINUTE_CHECKS:
        check()


def test_work_that_hangs_ends_the_worker(monkeypatch):
    ended = threading.Event()

    def end(code):
        ended.set()
        raise SystemExit(code)

    monkeypatch.setattr(worker.os, "_exit", end)
    monkeypatch.setattr(worker.logging, "shutdown", lambda: None)
    dog = worker._Watchdog(interval=0.02)
    dog.start()
    with dog.watch("quick work", 60):
        time.sleep(0.1)
    time.sleep(0.1)
    assert not ended.is_set()   # neither healthy work nor an idle worker
    with dog.watch("a job", 0.05):
        assert ended.wait(10)


def test_the_time_limits_are_above_every_timeout_inside():
    from app.config import get_settings

    s = get_settings()
    limits = worker.time_limits()
    assert limits["job"] > s.run_timeout_seconds + s.test_timeout_seconds + s.smoke_timeout_seconds + 600
    assert limits["reply"] > max(s.run_timeout_seconds, 600) + 600
    assert limits["video"] > 2 * 3600


# --------------------------------------------------------------------------- 6. the merge queue


def test_a_delivery_waiting_for_its_turn_gives_the_worker_back(client, project):
    tid = _task(client, project, [])
    appr = next(a for a in client.get(f"{API}/approvals?status=pending").json() if a["task_id"] == tid)
    r = client.post(f"{API}/approvals/{appr['id']}/approve", json={"target_hash": appr["target_hash"]})
    assert r.status_code == 200, r.text
    with gitrepo.merge_lock(project["id"]) as mine:
        assert mine is True
        with session_scope() as s:
            jobs_due(s)
        assert worker.run_one("w1") is True   # comes back at once
        with session_scope() as s:
            job = s.query(Job).filter_by(kind="deliver").one()
            assert job.status == "queued" and job.attempts == 0 and "being merged" in job.last_error
            jobs_due(s)
    drain()
    assert _task_row(tid)[0] == "completed"


# --------------------------------------------------------------------------- 7. small ones


def test_cancel_still_arrives_after_the_database_blinked(client, project, monkeypatch):
    tid = _task(client, project, [])
    with session_scope() as s:
        s.get(Task, tid).state = "cancelled"
    real, calls, stopped = agent_run.session_scope, [], []

    @contextmanager
    def blink():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("server closed the connection")
        with real() as s:
            yield s

    class Adapter:
        async def cancel_run(self, sid):
            stopped.append(sid)

    monkeypatch.setattr(agent_run, "session_scope", blink)
    monkeypatch.setattr(agent_run, "CANCEL_POLL_SECONDS", 0.01)
    asyncio.run(asyncio.wait_for(agent_run._watch_cancel(Adapter(), "s1", tid), 10))
    assert stopped == ["s1"] and len(calls) == 2


def test_a_machine_that_opens_no_shell_does_not_hold_the_hub(monkeypatch):
    from app.services import terminal_hub

    closed = []

    class Conn:
        async def create_process(self, **_):
            await asyncio.sleep(3600)

        def close(self):
            closed.append(1)

    async def connect(machine):
        return Conn(), "1.2.3.4"

    monkeypatch.setattr(terminal_hub, "ssh_connect", connect)
    monkeypatch.setattr(terminal_hub, "CONNECT_TIMEOUT", -4.9)
    backend = terminal_hub.SshBackend.__new__(terminal_hub.SshBackend)
    with pytest.raises(DomainError) as err:
        asyncio.run(asyncio.wait_for(backend.open({}, 80, 24), 10))
    assert err.value.code == "shell_timeout" and closed == [1]


def test_a_summary_that_kills_the_worker_is_not_tried_for_ever(client):
    with session_scope() as s:
        v = VideoNote(key="youtube:abcdefghijk", url="https://www.youtube.com/watch?v=abcdefghijk", site="youtube",
                      status="summarize", transcript="词", meta={"fetched": True})
        s.add(v)
        s.flush()
        vid = v.id
    for _ in range(videos.MAX_ATTEMPTS):
        with session_scope() as s:
            assert videos.claim_next(s) == vid
            s.get(VideoNote, vid).locked_until = datetime.now(UTC) - timedelta(minutes=1)
    with session_scope() as s:
        assert videos.claim_next(s) is None
        v = s.get(VideoNote, vid)
        assert v.status == "ready" and "中断" in v.meta["summary_error"] and v.transcript == "词"
        videos.rewrite(s, vid)
        assert videos.claim_next(s) == vid   # the owner's button starts over


def test_timed_checks_do_not_share_a_lock():
    import re
    from pathlib import Path

    seen: dict[str, str] = {}
    for f in (Path(tasks.__file__).parent).glob("*.py"):
        for lock in re.findall(r"pg_try_advisory_xact_lock\((\d+, \d+)\)", f.read_text(encoding="utf-8")):
            assert lock not in seen, f"{f.name} and {seen[lock]} both use {lock}"
            seen[lock] = f.name


def test_every_kind_of_job_has_a_word_for_the_rebuild_banner():
    assert set(pipeline.HANDLERS) <= set(drain_svc.JOB_WORDS)
