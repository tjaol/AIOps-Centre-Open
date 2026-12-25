"""Real octop adapter — Phase 5, not implemented yet.

Per spec §0(6) and §8 the real integration must be written against the installed
version and the official docs (see ARCHITECTURE_DECISIONS.md).
Until then this adapter only reports whether the CLI is installed and refuses to run,
so a task can never silently fall back to the Mock.
"""

from collections.abc import AsyncIterator
from typing import Any

from app.adapters._cli import cli_version
from app.adapters.base import AdapterNotAvailable


class OctopAdapter:
    name = "octop"

    async def check_health(self) -> dict[str, Any]:
        info = await cli_version("octop")
        info["status"] = "unhealthy"
        info["detail"] = f"real adapter not implemented yet (Phase 5); {info['detail']}"
        return info

    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str:
        raise AdapterNotAvailable("octop adapter is not implemented yet (Phase 5)")

    async def stream_events(self, session_id: str) -> AsyncIterator[dict[str, Any]]:
        raise AdapterNotAvailable("octop adapter is not implemented yet (Phase 5)")
        yield {}  # pragma: no cover

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None:
        raise AdapterNotAvailable("not implemented")

    async def cancel_run(self, session_id: str) -> None:
        return None

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None:
        raise AdapterNotAvailable("not implemented")
