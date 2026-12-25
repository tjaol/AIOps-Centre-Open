"""What agents use outside task runs: conversations, brainstorms, terminal steps, video summaries, retrospectives and
lessons (ADR-252).

They are written to usage_records like a run's, with `source` saying what they were, so the cost pages and the
estimate of an account's quota see them. The owner (Dec 23): recorded, but not counted against the 24-hour caps or a
project's budget; those keep looking at task runs only (TASK_RUNS)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from app.db import session_scope
from app.models import AgentInstance, Project, UsageRecord

log = logging.getLogger(__name__)

TASK_RUNS = UsageRecord.source == "run"
_what: ContextVar[tuple[str, int | None]] = ContextVar("usage_meter", default=("chat", None))


@contextmanager
def metered(source: str, project_id: int | None = None) -> Iterator[None]:
    """Everything an agent uses in here is recorded as `source` (asyncio.run takes the context along)."""
    token = _what.set((source, project_id))
    try:
        yield
    finally:
        _what.reset(token)


def record(agent: AgentInstance, adapter: str, event: dict[str, Any]) -> None:
    """One "usage" event of an agent. Bookkeeping never costs the owner the answer."""
    source, project_id = _what.get()
    try:
        with session_scope() as s:
            if project_id is not None and s.get(Project, project_id) is None:
                project_id = None
            s.add(UsageRecord(
                source=source, agent_instance_id=agent.id, project_id=project_id, provider=agent.provider_id,
                model=str(event.get("model") or "unknown")[:200],
                input_tokens=event.get("input_tokens"), output_tokens=event.get("output_tokens"),
                cache_read_tokens=event.get("cache_read_tokens"), estimated_cost=event.get("estimated_cost"),
                source_accuracy="simulated" if adapter == "mock" else str(event.get("source_accuracy") or "unknown")))
    except Exception:  # noqa: BLE001
        log.warning("usage of %s (%s) not recorded", agent.id, source, exc_info=True)
