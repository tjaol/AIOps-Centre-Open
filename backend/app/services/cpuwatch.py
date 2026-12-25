"""What kept the api container busy, written down while it happens (ADR-257).

On Dec 23 at 10:38 UTC the api container was seen at 160% CPU, nine minutes later at 10%, and nothing said why. A
rebuild also throws the container's logs away. So the api reads its container's CPU counter every 15 seconds (one small
file, no database); only when that shows more than one full core does it look at which programs ran and which addresses
were being answered. One line in the log, and a note in the database that survives a rebuild.

A busy platform is normal: this never counts as an error and never starts a repair. Program names only, never their
arguments, and addresses as documented, never ids or questions."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger(__name__)

KEY = "cpu_spikes"     # internal app_settings row; left out of the pages' fingerprint (ws.PARTS)
EVERY = 15.0           # seconds between two reads
OVER = 100.0           # percent of one core
AGAIN = 600.0          # seconds between two notes
KEEP = 20
TOP = 3

# (file, line's first word or "", units per second)
COUNTERS = (("/sys/fs/cgroup/cpu.stat", "usage_usec", 1e6),
            ("/sys/fs/cgroup/cpuacct/cpuacct.usage", "", 1e9),
            ("/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage", "", 1e9))


def cpu_seconds(counters: tuple[tuple[str, str, float], ...] = COUNTERS) -> float | None:
    """CPU time of everything in this container so far; None where it cannot be read."""
    for path, word, units in counters:
        try:
            content = Path(path).read_text()
            if not word:
                return int(content) / units
            for line in content.splitlines():
                name, _, value = line.partition(" ")
                if name == word:
                    return int(value) / units
        except (OSError, ValueError):
            continue
    return None


def processes(proc: str = "/proc") -> dict[int, tuple[str, float]]:
    """pid -> (program name, CPU seconds so far). Never the command line: it can hold a token or a question."""
    tick = os.sysconf("SC_CLK_TCK")
    out: dict[int, tuple[str, float]] = {}
    for entry in os.listdir(proc):
        if not entry.isdigit():
            continue
        try:
            name = Path(proc, entry, "comm").read_text().strip()
            fields = Path(proc, entry, "stat").read_text().rpartition(")")[2].split()
            out[int(entry)] = (name[:32], (int(fields[11]) + int(fields[12])) / tick)
        except (OSError, ValueError, IndexError):   # it ended just now
            continue
    return out


class Traffic:
    """What is being answered, and what was since the last read. Costs two clock reads per request."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.open: dict[int, Scope] = {}
        self.done: dict[str, list[float]] = defaultdict(lambda: [0, 0.0])   # address -> times, seconds

    @staticmethod
    def address(scope: Scope) -> str:
        """As documented: the real path can hold ids or a one-time code."""
        path = getattr(scope.get("route"), "path", "")
        return f"{scope['method']} {path or '(no such address)'}"

    def answering(self) -> list[str]:
        return sorted({self.address(s) for s in list(self.open.values())})

    def window(self) -> list[dict[str, Any]]:
        """The busiest addresses since the last call."""
        done, self.done = self.done, defaultdict(lambda: [0, 0.0])
        top = sorted(done.items(), key=lambda kv: kv[1][1], reverse=True)[:TOP]
        return [{"address": a, "times": int(n), "seconds": round(took, 1)} for a, (n, took) in top]


traffic = Traffic()


class CountRequests:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = traffic.clock()
        traffic.open[id(scope)] = scope
        try:
            await self.app(scope, receive, send)
        finally:
            traffic.open.pop(id(scope), None)
            seen = traffic.done[traffic.address(scope)]
            seen[0] += 1
            seen[1] += traffic.clock() - started


class CpuWatch:
    def __init__(self, *, read: Callable[[], float | None] = cpu_seconds,
                 look: Callable[[], dict[int, tuple[str, float]]] = processes,
                 clock: Callable[[], float] = time.monotonic, wait: Callable[[float], None] = time.sleep,
                 save: Callable[[dict[str, Any]], None] | None = None, seen: Traffic = traffic) -> None:
        self.read, self.look, self.clock, self.wait, self.seen = read, look, clock, wait, seen
        self.save = save or keep
        self.last: tuple[float, float] | None = None   # when, CPU seconds
        self.since: float | None = None                # start of the busy time that is going on
        self.note: dict[str, Any] | None = None        # ... if it was written down
        self.noted_at = float("-inf")

    def step(self) -> bool:
        """One read. False: there is no counter to read here."""
        now, used = self.clock(), self.read()
        if used is None:
            return False
        before, self.last = self.last, (now, used)
        busiest = self.seen.window()
        if before is None or now <= before[0]:
            return True
        percent = round((used - before[1]) / (now - before[0]) * 100)
        if percent > OVER:
            if self.since is None:
                self.since = before[0]
                if now - self.noted_at >= AGAIN:
                    self._begin(now, percent, busiest)
            elif self.note is not None:
                self.note["percent"] = max(self.note["percent"], percent)
        elif self.since is not None:
            if self.note is not None:
                self.note["seconds"] = round(before[0] - self.since)
                log.warning("CPU back to %s%% of one core; it was above %.0f%% for about %s s, at most %s%%",
                            percent, OVER, self.note["seconds"], self.note["percent"])
                self.save(self.note)
            self.since = self.note = None
        return True

    def _begin(self, now: float, percent: int, busiest: list[dict[str, Any]]) -> None:
        self.noted_at = now
        answering = self.seen.answering()[:10]
        first, t0 = self.look(), self.clock()
        self.wait(1.0)
        second, took = self.look(), max(self.clock() - t0, 0.001)
        spent = sorted(((cpu - first.get(pid, ("", 0.0))[1], name) for pid, (name, cpu) in second.items()),
                       reverse=True)
        top = [{"name": name, "percent": round(cpu / took * 100)} for cpu, name in spent[:TOP] if cpu > 0]
        self.note = {"at": datetime.now(UTC).isoformat(), "percent": percent, "seconds": None, "processes": top,
                     "answering": answering, "busiest": busiest}
        log.warning("CPU at %s%% of one core. Programs: %s. Answering: %s. Busiest since the last look: %s", percent,
                    ", ".join(f"{p['name']} {p['percent']}%" for p in top) or "none still running",
                    ", ".join(answering) or "nothing",
                    ", ".join(f"{b['address']} x{b['times']} ({b['seconds']} s)" for b in busiest) or "nothing")
        self.save(self.note)


def keep(note: dict[str, Any]) -> None:
    """Add this note, or complete it when the busy time is over. Only the last KEEP stay."""
    from app.db import session_scope
    from app.models import AppSetting

    try:
        with session_scope() as s:
            row = s.get(AppSetting, KEY)
            others = [n for n in _notes(row) if n.get("at") != note["at"]]
            value = [*others, dict(note)][-KEEP:]
            if row is None:
                s.add(AppSetting(key=KEY, value=value, updated_by="system"))
            else:
                row.value = value
    except Exception as exc:  # noqa: BLE001 - the line is in the log all the same
        log.warning("could not keep the note about the CPU: %s", type(exc).__name__)


def _notes(row: Any) -> list[dict[str, Any]]:
    return list(row.value) if row is not None and isinstance(row.value, list) else []


def notes(session: Any) -> list[dict[str, Any]]:
    """Newest first."""
    from app.models import AppSetting

    return _notes(session.get(AppSetting, KEY))[::-1]


async def forever() -> None:
    watch = CpuWatch()
    while True:
        try:
            if not await asyncio.to_thread(watch.step):
                return   # not in a container, or not readable: there is nothing to watch
        except Exception as exc:  # noqa: BLE001 - only an observer
            log.warning("looking at the CPU failed: %s", type(exc).__name__)
        await asyncio.sleep(EVERY)
