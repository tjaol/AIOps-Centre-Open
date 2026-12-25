"""In-memory plumbing shared by the real adapters: an event queue per run and the
permission-request round trip (adapter -> platform -> human -> adapter)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from app.adapters.policy import person_only
from app.adapters.prompts import owner_words_prompt

_DONE = {"type": "done"}
MAX_ARG_CHARS = 4_000


def short(value: Any, limit: int = MAX_ARG_CHARS) -> Any:
    """Keep event payloads small; the DB stores events forever."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"... [{len(value) - limit} chars cut]"
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) <= limit:
        return value
    return text[:limit] + f"... [{len(text) - limit} chars cut]"


class RunSession:
    def __init__(self, *, run_id: str, role: str, workspace: str) -> None:
        self.run_id = run_id
        self.role = role
        self.workspace = workspace
        # Domains the sandboxed shell may reach (ADR-027); empty = no network.
        self.network_allowlist: list[str] = []
        # ADR-199: a brainstorm answer may search the web and open links (read-only, no shell)
        self.web = False
        # ADR-224: the chat's permission mode (manual / accept_edits / auto) for chat_work runs
        self.mode = ""
        # ADR-266: what the owner said while the run is at work and the agent has not read yet
        self.words: list[dict[str, Any]] = []
        self.queue: asyncio.Queue[dict[str, Any] | BaseException] = asyncio.Queue()
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.cancelled = False
        self.finished = False
        self.task: asyncio.Task[None] | None = None

    def emit(self, event: dict[str, Any]) -> None:
        self.queue.put_nowait(event)

    def take_words(self) -> str:
        """The owner's words as the agent is told them, "" when there are none; they count as read from here on."""
        if not self.words:
            return ""
        words, self.words = self.words, []
        self.emit({"type": "owner_words_read", "ids": [w["id"] for w in words]})
        return owner_words_prompt(words)

    def fail(self, exc: BaseException) -> None:
        self.queue.put_nowait(exc)

    def done(self) -> None:
        if not self.finished:
            self.finished = True
            self.queue.put_nowait(dict(_DONE))

    async def ask(self, *, tool: str, tool_input: dict[str, Any], reason: str, risk: str,
                  cwd: str = "") -> dict[str, Any]:
        """Emit a permission_request and wait until the platform calls `resolve`."""
        request_id = uuid.uuid4().hex
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = fut
        self.emit({
            "type": "permission_request", "request_id": request_id, "tool": tool,
            "input": short(tool_input), "cwd": cwd or self.workspace, "reason": reason, "risk": risk,
            # ADR-185: checked on the whole input; the stored copy above is cut at MAX_ARG_CHARS.
            "person_only": person_only(tool_input),
        })
        try:
            return await fut
        finally:
            # Also reached when the agent withdraws the request (e.g. Claude Code cancels it once the
            # command that needed it has finished); the platform then stops waiting for a human.
            self.pending.pop(request_id, None)

    def is_pending(self, request_id: str) -> bool:
        fut = self.pending.get(request_id)
        return fut is not None and not fut.done()

    def resolve(self, request_id: str, decision: dict[str, Any]) -> bool:
        """Deliver the human's decision. False if the agent already withdrew the request."""
        fut = self.pending.get(request_id)
        if fut is None or fut.done():
            return False
        fut.set_result(decision)
        return True

    def deny_all_pending(self, message: str) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_result({"approved": False, "reason": message})

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            item = await self.queue.get()
            if isinstance(item, BaseException):
                raise item
            yield item
            if item.get("type") == "done":
                return
