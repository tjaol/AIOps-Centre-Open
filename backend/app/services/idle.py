"""Sleep while nobody uses the platform (ADR-254).

The owner, Dec 23: the containers used 20-30% of a core while nobody was using them, and he wants a switch with several
levels. Asleep, the platform looks around less often; nothing is switched off:

- *in use* = a person did something in a page (it says so at most once a minute), changed something through the api,
  or there is work: a job, an answer being written, a video, an agent in a terminal, a task on its way.
- two minutes without any of that it is *quiet*: whatever changes is announced anyway, so only the looking around for
  things nobody announced slows down a little (QUIET). It never gets there with the level "off".
- after a longer while the workers, the api's loops and the open pages slow down for real (LEVELS).
- a person or new work wakes everything at once: the workers through the notification they already listen to
  (ADR-055), the api because the request arrives there, the pages through their socket.

Every process keeps its own `Watch`. The only thing stored is when a person was last here, so there is no shared
"asleep" flag that could be left on by a crash. A process that has just started counts as used."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope

log = logging.getLogger(__name__)

SEEN_KEY = "idle_person_seen"   # internal app_settings row; its updated_at is when a person last did something
# Seconds between two writes of it. Shorter than the minute a page keeps between two signs of life: at a full minute a
# sign that came a moment early was not written, and the workers counted a person at the page as gone two minutes.
TELL_EVERY = 50.0


@dataclass(frozen=True)
class Level:
    """Seconds. `after`: without use before it sleeps. Then how often: workers look for work nobody announced,
    the slower timed checks run, open pages are compared with the database, project folders are compared."""

    after: float
    work: float
    checks: float
    pages: float
    folders: float


LEVELS: dict[str, Level | None] = {
    "off": None,
    "light": Level(after=900, work=5, checks=120, pages=5, folders=60),
    "standard": Level(after=600, work=30, checks=300, pages=15, folders=300),
    "deep": Level(after=300, work=120, checks=900, pages=30, folders=900),
}

QUIET_AFTER = 120.0   # seconds; twice the minute a page keeps between two signs of life of the person at it
# Quiet: the same fields as a Level, never slower than the lightest one.
QUIET: dict[str, float] = {"work": 5.0, "pages": 3.0, "folders": 30.0, "checks": 60.0}


def level_name(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in LEVELS:
        raise ValueError("must be off, light, standard or deep")
    return value.strip()


# One statement, because the workers ask it every second while awake.
#   due:  something a worker can take now, or has to take back from a dead one
#   busy: any work at all, also the kind that only waits for its next step
LOOK = text("""
SELECT
  (EXISTS (SELECT 1 FROM jobs WHERE (status = 'queued' AND run_after <= now())
                                 OR (status = 'running' AND lease_expires_at < now()))
   OR EXISTS (SELECT 1 FROM conversation_messages
              WHERE (status = 'pending' AND (locked_until IS NULL OR locked_until <= now()))
                 OR (status = 'running' AND locked_until < now()))
   OR EXISTS (SELECT 1 FROM video_notes
              WHERE status IN ('pending', 'summarize', 'vision') OR (status = 'running' AND locked_until < now()))
  ) AS due,
  (EXISTS (SELECT 1 FROM jobs WHERE status IN ('queued', 'running'))
   OR EXISTS (SELECT 1 FROM conversation_messages WHERE status IN ('pending', 'running', 'machine'))
   OR EXISTS (SELECT 1 FROM video_notes WHERE status IN ('pending', 'running', 'summarize', 'vision'))
   OR EXISTS (SELECT 1 FROM terminal_sessions WHERE status = 'open' AND agent->>'state' = 'running')
   OR EXISTS (SELECT 1 FROM tasks WHERE state IN ('queued', 'running', 'awaiting_tool_approval', 'reviewing', 'rework'))
   OR EXISTS (SELECT 1 FROM tasks t WHERE t.state = 'awaiting_approval'   -- approved: waits for its CI or merge
              AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.task_id = t.id AND a.status = 'pending'))
  ) AS busy,
  (SELECT value #>> '{}' FROM app_settings WHERE key = 'idle_sleep') AS level,
  (SELECT extract(epoch FROM now() - updated_at) FROM app_settings WHERE key = 'idle_person_seen') AS person_ago
""")


@dataclass(frozen=True)
class Look:
    due: bool
    busy: bool
    level: str
    person_ago: float | None


def look(session: Session) -> Look:
    row = session.execute(LOOK).one()
    try:
        level = level_name(row.level if row.level is not None else get_settings().idle_sleep)
    except ValueError:
        level = "standard"
    return Look(due=bool(row.due), busy=bool(row.busy), level=level,
                person_ago=None if row.person_ago is None else float(row.person_ago))


class Watch:
    """One process's view: is the platform in use, and how long may its loops wait."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.used_at = clock()
        self.level = "off"   # until the first look
        self._told_at = float("-inf")
        self._lock = threading.Lock()

    def see(self, seen: Look) -> Look:
        self.level = seen.level
        now = self.clock()
        if seen.busy or seen.due:
            self.used_at = now
        elif seen.person_ago is not None:
            self.used_at = max(self.used_at, now - max(seen.person_ago, 0.0))
        return seen

    @property
    def asleep(self) -> bool:
        level = LEVELS[self.level]
        return level is not None and self.clock() - self.used_at >= level.after

    @property
    def quiet(self) -> bool:
        """Between awake and asleep: nothing to do and nobody at a page for two minutes."""
        return LEVELS[self.level] is not None and not self.asleep and self.clock() - self.used_at >= QUIET_AFTER

    @property
    def calm(self) -> bool:
        return self.asleep or self.quiet

    def every(self, awake: float, what: str) -> float:
        """Seconds between two rounds of a loop: `awake` in use, longer when quiet or asleep (never more often)."""
        level = LEVELS[self.level]
        if level is not None and self.asleep:
            return max(awake, getattr(level, what))
        return max(awake, QUIET[what]) if self.quiet else awake

    def person(self) -> None:
        """A person is here: awake at once in this process, and the others are told."""
        self.used_at = self.clock()
        with self._lock:
            if self.used_at - self._told_at < TELL_EVERY:
                return
            self._told_at = self.used_at
        from app.workers.queue import wake_workers

        try:
            with session_scope() as s:
                s.execute(text("INSERT INTO app_settings (key, value, updated_by, updated_at) "
                               "VALUES (:k, 'true'::jsonb, 'system', now()) "
                               "ON CONFLICT (key) DO UPDATE SET updated_at = now()"), {"k": SEEN_KEY})
                wake_workers(s)
        except Exception:  # noqa: BLE001 - the person's own request must not fail because of this
            self._told_at = float("-inf")
            log.warning("could not note that a person is here", exc_info=True)

    async def nap(self, awake: float, what: str, stop: Callable[[], bool] = lambda: False) -> None:
        """Wait for the next round. In steps of a second (no database), so waking up is noticed at once."""
        start = self.clock()
        while not stop() and (left := start + self.every(awake, what) - self.clock()) > 0:
            await asyncio.sleep(min(left, 1.0))

    def nap_thread(self, awake: float, what: str) -> None:
        start = self.clock()
        while (left := start + self.every(awake, what) - self.clock()) > 0:
            time.sleep(min(left, 1.0))


watch = Watch()   # the api's; a worker makes its own


def _look_once() -> None:
    with session_scope() as s:
        watch.see(look(s))


async def forever() -> None:
    """The api's look-around: notices new work of the workers, and when it is time to sleep."""
    while True:
        try:
            await asyncio.to_thread(_look_once)
        except Exception:  # noqa: BLE001 - the database restarts: keep what we know
            log.exception("looking whether the platform is in use failed")
        await watch.nap(5.0, "pages")
