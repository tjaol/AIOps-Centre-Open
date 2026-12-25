"""Ask an agent's program how it is, once for everybody who wants to know (ADR-257).

A check starts the agent's command line program, some of them a small server too. Opening the self-check window a few
times, or in two tabs, started all of them each time. Within a minute the same answer is given again; "check again"
asks anew. A question that is just being asked is shared by everyone, whichever thread they are in."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

from app.adapters.registry import get_adapter
from app.models import AgentInstance

GOOD_FOR = 60.0       # seconds a healthy answer is given again
BAD_FOR = 10.0        # another one: somebody is probably just repairing the login


@dataclass
class _Asked:
    at: float = 0.0
    answer: Future[dict[str, Any]] = field(default_factory=Future)

    def usable(self, now: float, fresh: bool) -> bool:
        if not self.answer.done():
            return True
        if fresh or self.answer.exception() is not None:
            return False
        return now - self.at < (GOOD_FOR if self.answer.result().get("status") == "healthy" else BAD_FOR)


_asked: dict[str, _Asked] = {}
_lock = threading.Lock()
clock: Callable[[], float] = time.monotonic


def reset() -> None:
    with _lock:
        _asked.clear()


async def check(agent: AgentInstance, *, fresh: bool = False) -> dict[str, Any]:
    """adapter.check_health(), shared. `fresh`: not an old answer (one being asked right now is not old)."""
    # Another adapter, account or model is another question.
    key = json.dumps([agent.id, agent.adapter, agent.config_json], sort_keys=True, default=str)
    with _lock:
        known = _asked.get(key)
        if known is None or not known.usable(clock(), fresh):
            mine = known = _asked[key] = _Asked()
            mine.answer.set_running_or_notify_cancel()   # a waiting caller that gives up must not cancel it for all
        else:
            mine = None
    if mine is None:
        shared: dict[str, Any] = await asyncio.wrap_future(known.answer)
        return dict(shared)
    try:
        result = await get_adapter(agent).check_health()
    except BaseException as exc:
        # Cut off by this caller's own time limit: the others learn that there was no answer.
        mine.answer.set_exception(exc if isinstance(exc, Exception) else TimeoutError("the check was cut off"))
        raise
    mine.at = clock()
    mine.answer.set_result(dict(result))
    return result
