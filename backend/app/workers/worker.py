"""Worker process: claims jobs from Postgres, runs them, keeps the lease alive.

Run with:  python -m app.workers.worker
Scale with: docker compose up --scale worker=3
"""

from __future__ import annotations

import contextlib
import logging
import os
import select
import signal
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.services import (
    align,
    digest,
    distill,
    errwatch,
    graduation,
    healthwatch,
    ideas,
    idle,
    incubator,
    incubator_loop,
    model_auto,
    portfolio,
    proof,
    quota,
    retention,
    runtime_settings,
    selfcheck,
    selfrepair,
    stale,
    tasks,
    waiting,
)
from app.workers import queue

log = logging.getLogger("aiops.worker")


class _Heartbeat(threading.Thread):
    def __init__(self, job_id: int, worker_id: str, interval: float) -> None:
        super().__init__(daemon=True)
        self.job_id, self.worker_id, self.interval = job_id, worker_id, interval
        self.stop_event = threading.Event()

    def run(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                with session_scope() as s:
                    held = queue.heartbeat(s, self.job_id, self.worker_id)
                if not held:
                    log.warning("job %s: lease lost (taken over or finished elsewhere); this worker's result "
                                "will not overwrite it", self.job_id)
                    return
            except Exception:  # noqa: BLE001
                log.exception("heartbeat failed for job %s", self.job_id)


UNHEARD_SECONDS = 5.0   # between two looks while job notifications do not work, however deep the sleep


class _Waker:
    """Sleeps until a job is enqueued (Postgres LISTEN/NOTIFY) or the poll interval passes (ADR-055).

    Any problem with the listening connection just falls back to plain polling, as before."""

    def __init__(self) -> None:
        self.conn: psycopg.Connection[Any] | None = None
        self.retry_at = 0.0

    def _connect(self) -> psycopg.Connection[Any] | None:
        if self.conn is None and time.monotonic() >= self.retry_at:
            try:
                url = make_url(get_settings().database_url).set(drivername="postgresql")
                self.conn = psycopg.connect(url.render_as_string(hide_password=False), autocommit=True,
                                            connect_timeout=5)
                self.conn.execute(f"LISTEN {queue.CHANNEL}")
            except Exception as exc:  # noqa: BLE001 - DB not up yet etc.
                log.warning("job notifications unavailable, polling only: %s", exc)
                self.conn, self.retry_at = None, time.monotonic() + 30
        return self.conn

    def wait(self, stopping: threading.Event, timeout: float) -> None:
        listening = self.conn is not None
        conn = self._connect()
        if conn is None:
            stopping.wait(min(timeout, UNHEARD_SECONDS))
            return
        if not listening:   # what was announced before we listened is not repeated: look again soon
            timeout = min(timeout, 1.0)
        try:
            end = time.monotonic() + timeout
            while not stopping.is_set():
                if any(True for _ in conn.notifies(timeout=0, stop_after=1)):
                    return
                left = end - time.monotonic()
                if left <= 0:
                    return
                # Asleep this waits for minutes (ADR-254): on the socket, not in psycopg's own loop, which wakes
                # ten times a second; in short steps, so that `docker stop` ends the worker at once.
                select.select([conn.fileno()], [], [], min(left, 1.0))
        except Exception:  # noqa: BLE001 - connection lost: poll, reconnect later
            log.warning("job notification connection lost; polling until it is back")
            self.close()
            self.retry_at = time.monotonic() + 5
            stopping.wait(min(timeout, UNHEARD_SECONDS))

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None


def run_chat() -> bool:
    from app.workflows.chat import run_one as reply_one

    return reply_one()


def run_video() -> bool:
    from app.services.videos import run_one as read_one

    return read_one()


def run_one(worker_id: str) -> bool:
    """Claim and execute at most one job. Returns True if a job was processed."""
    from app.workflows.pipeline import Deferred, execute_job, mark_job_failed

    with session_scope() as s:
        queue.reap_expired(s)
    with session_scope() as s:
        job = queue.claim(s, worker_id)
        if job is not None:
            s.expunge(job)
    if job is None:
        return False
    log.info("claimed job %s kind=%s task=%s attempt=%s", job.id, job.kind, job.task_id, job.attempts)
    hb = _Heartbeat(job.id, worker_id, max(get_settings().job_lease_seconds / 3, 1))
    hb.start()
    try:
        execute_job(job)
    except Deferred as d:
        with session_scope() as s:
            queue.defer(s, job.id, d.seconds, d.reason, worker_id=worker_id)
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("job %s failed: %s", job.id, traceback.format_exc())
        mark_job_failed(job.id, f"{type(exc).__name__}: {exc}", worker_id=worker_id, trace=traceback.format_exc())
        return True
    finally:
        hb.stop_event.set()
    with session_scope() as s:
        if not queue.finish(s, job.id, "done", worker_id=worker_id):
            log.warning("job %s finished here after its lease was lost; left to the worker that holds it", job.id)
    return True


class _Watchdog(threading.Thread):
    """ADR-251: one piece of work has a time limit no healthy one reaches. Every step inside has its own timeout; a
    step that hangs all the same kept its lease through the heartbeat, looked "running" for ever and held a worker.
    Past the limit the process ends: Docker starts it again and the work is taken back like after any crash."""

    def __init__(self, interval: float = 15.0) -> None:
        super().__init__(daemon=True, name="watchdog")
        self.interval = interval
        self.current: tuple[str, float] | None = None   # (what, monotonic deadline)

    @contextlib.contextmanager
    def watch(self, what: str, seconds: float) -> Iterator[None]:
        self.current = (what, time.monotonic() + seconds)
        try:
            yield
        finally:
            self.current = None

    def overdue(self) -> str:
        now = self.current
        return now[0] if now is not None and time.monotonic() > now[1] else ""

    def run(self) -> None:
        while True:
            time.sleep(self.interval)
            what = self.overdue()
            if what:
                log.critical("%s hangs far past every timeout; restarting this worker so it is taken back", what)
                logging.shutdown()
                os._exit(70)


def time_limits() -> dict[str, float]:
    """Seconds after which each kind of work counts as hung: all its own timeouts together, and a good margin."""
    s = get_settings()
    with session_scope() as db:
        run = float(runtime_settings.get(db, "run_timeout_seconds"))
        video = float(runtime_settings.get(db, "video_max_minutes")) * 60
    margin = 1800.0
    return {"job": 2 * run + 3 * s.test_timeout_seconds + 2 * s.smoke_timeout_seconds + margin,
            "reply": max(run, 600.0) + margin,
            "video": 6 * video + 2 * 600 + 2 * margin}


class _Housekeeper(threading.Thread):
    """The timed checks of every worker (each takes its own lock, so one worker does it). ADR-251: in a thread of
    their own. They ran between two pieces of work, so with all workers busy nobody took back a dead worker's job,
    resumed a task after its quota came back, started a scheduled one or followed the CI."""

    def __init__(self, worker_id: str, stopping: threading.Event, watch: idle.Watch | None = None) -> None:
        super().__init__(daemon=True, name="housekeeping")
        self.worker_id, self.stopping, self.watch = worker_id, stopping, watch or idle.Watch()

    def run(self) -> None:
        next_seen = 0.0  # ADR-128: tell the self-check this worker is alive, at start and every minute
        next_cleanup = time.monotonic() + 60  # first clean-up a minute after start
        next_check = time.monotonic() + 30
        next_slow = next_check
        while not self.stopping.is_set():
            now = time.monotonic()
            _tick("recovering jobs of lost workers", reap)
            if now >= next_seen:
                next_seen = now + 60
                _tick("recording worker heartbeat", lambda: seen(self.worker_id))
            if now >= next_cleanup:
                next_cleanup = now + retention.INTERVAL.total_seconds()
                _tick("log retention clean-up", clean_up)
            if now >= next_check:
                next_check = now + 60
                slow = now >= next_slow or not self.watch.asleep
                if slow:
                    next_slow = now + self.watch.every(60, "checks")
                for what, check in MINUTE_CHECKS:
                    if not slow and what not in ALWAYS:
                        continue
                    if self.stopping.is_set():
                        return
                    _tick(what, check)
            self.stopping.wait(60 if self.watch.asleep else HOUSEKEEPING_SECONDS)


HOUSEKEEPING_SECONDS = 10


def _tick(what: str, check: Callable[[], Any]) -> None:
    """One check; what it did is logged, and its failure never stops the others."""
    try:
        done = check()
        if done:
            log.info("%s: %s", what, done)
    except Exception:  # noqa: BLE001
        log.exception("%s failed", what)


def reap() -> int:
    with session_scope() as s:
        return queue.reap_expired(s)


def seen(worker_id: str) -> None:
    with session_scope() as s:
        selfcheck.worker_seen(s, worker_id)


def clean_up() -> Any:
    with session_scope() as s:
        result = retention.purge_if_due(s)
    return result if result and (result.get("events") or result.get("artifacts")) else None


def _in_session(check: Callable[[Session], Any]) -> Callable[[], Any]:
    def run() -> Any:
        with session_scope() as s:
            return check(s)
    return run


MINUTE_CHECKS: tuple[tuple[str, Callable[[], Any]], ...] = (
    ("daily digest", _in_session(digest.push_if_due)),
    ("weekly model comparison", _in_session(model_auto.weekly_if_due)),   # ADR-216
    ("resumed tasks after a usage limit", _in_session(waiting.resume_waiting)),
    ("cleared stale tasks", _in_session(stale.sweep)),   # ADR-180: stopped, but the problem is gone
    ("read plan quota", quota.probe_if_due),   # ADR-220: each account's plan quota, every 15 min
    ("agent health check", _in_session(healthwatch.check_if_due)),
    ("incubator moved projects", _in_session(incubator.tick)),   # ADR-148
    ("incubator loop", _in_session(incubator_loop.step)),   # ADR-150
    ("incubator ideas", _in_session(ideas.tick)),   # ADR-149
    ("incubator graduation", _in_session(graduation.step)),   # ADR-182
    ("incubator monthly", _in_session(portfolio.monthly_tick)),   # ADR-190
    ("proof", proof.tick),   # ADR-154: repo, push, CI runs
    ("lessons", _in_session(distill.tick)),   # ADR-166: mistakes -> lessons -> documents
    ("self-repair", selfrepair.tick),   # ADR-253: errors that waited for a fix task, merged fixes
    ("started scheduled tasks", _in_session(tasks.start_scheduled)),
    ("cards answered by themselves", _in_session(align.tick)),   # ADR-265: 30 minutes without an answer
)


# ADR-254: these keep their minute while the platform sleeps, because somebody set a time or waits for the result.
ALWAYS = {"daily digest", "resumed tasks after a usage limit", "proof", "started scheduled tasks",
          "cards answered by themselves"}


def work_once(worker_id: str, watchdog: _Watchdog) -> bool:
    """One piece of work, if there is any. ADR-138: the owner is waiting for an answer, so replies go before task
    jobs. ADR-209: then the video links agents are waiting to understand, then task jobs."""
    limits = time_limits()
    with watchdog.watch("a reply in a conversation", limits["reply"]):
        if run_chat():
            return True
    with watchdog.watch("reading a video", limits["video"]):
        if run_video():
            return True
    with watchdog.watch("a task's job", limits["job"]):
        return run_one(worker_id)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    log.info("worker %s started", worker_id)
    poll = get_settings().worker_poll_seconds
    waker = _Waker()
    watch = idle.Watch()   # ADR-254
    watchdog = _Watchdog()
    watchdog.start()
    housekeeper = _Housekeeper(worker_id, stopping, watch)
    errwatch.start(stopping)
    with errwatch.watching("worker"):   # ADR-253
        housekeeper.start()
        while not stopping.is_set():
            try:
                # One question instead of three claims with their settings (about ten statements) every second.
                with session_scope() as s:
                    due = watch.see(idle.look(s)).due
                if not (due and work_once(worker_id, watchdog)):
                    waker.wait(stopping, watch.every(poll, "work"))
            except Exception:  # noqa: BLE001 - DB down etc.: keep the worker alive
                log.exception("worker loop error")
                stopping.wait(5)
    waker.close()
    housekeeper.join(timeout=5)   # a check that is just running may finish; each one recovers from being cut off
    try:
        with session_scope() as s:
            selfcheck.worker_gone(s, worker_id)
    except Exception:  # noqa: BLE001 - the database may be going down too; its row goes stale after 3 minutes
        log.warning("worker %s could not sign off", worker_id)
    log.info("worker %s stopped", worker_id)


if __name__ == "__main__":
    main()
