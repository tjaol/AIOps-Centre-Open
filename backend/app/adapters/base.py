"""Unified agent adapter contract (spec §8).

Event dicts yielded by `stream_events` use these `type` values:
  message      {"text"}
  tool_call    {"tool", "args"}
  file_changed {"path", "change"}
  usage        {"model", "input_tokens", "output_tokens", "cache_read_tokens", "source_accuracy"}   (None = unknown)
               input_tokens counts cache reads at CACHE_READ_WEIGHT (ADR-189); cache_read_tokens is the raw count
  permission_request {"request_id", "command", "cwd"}   (Phase 3; Mock does not emit it yet)
  review.result {"verdict", "summary", "findings": [...]}   (reviewer role only)
  done         {}
"""

import re
from collections.abc import AsyncIterator
from typing import Any, Protocol

# A cached input token costs a tenth of a fresh one with both Anthropic and OpenAI (ADR-189). Budgets, quotas and
# the incubation cap compare input_tokens, so input_tokens = fresh + cache writes + CACHE_READ_WEIGHT x cache reads.
CACHE_READ_WEIGHT = 0.1


def budget_input(fresh: int, cache_write: int = 0, cache_read: int = 0) -> int:
    """Input tokens as budgets count them: cache reads at a tenth (ADR-189)."""
    return int(fresh) + int(cache_write) + round(CACHE_READ_WEIGHT * int(cache_read))


class AdapterError(RuntimeError):
    """The agent itself failed (crash, protocol error)."""


class ModelRefused(AdapterError):
    """ADR-263: the account may not use the model that was asked for (its plan lacks it, or it needs usage credits).
    `asked` is the model the platform asked for ("" = the account's default); filled in by the caller."""

    asked: str = ""


# What Claude Code and Codex say then. Not a usage limit (waiting.is_provider_limit): waiting does not help, another
# model does. "Fable 5.2 requires usage credits. Switch to another model to continue."
_REFUSED = re.compile(
    r"usage credits|switch to another model|issue with the selected model|"
    r"\bmodel\b.{0,120}(may not have access|do(es)? not have access|not supported when using codex|"
    r"not available (on|for|with) your)|model_not_found", re.I | re.S)


def is_model_refusal(message: str | None) -> bool:
    """`message` must be the provider's own error, never an agent's answer (which may talk about anything)."""
    return bool(_REFUSED.search((message or "")[:1000]))


def provider_error(prefix: str, reason: str) -> AdapterError:
    """The error of a run the provider ended: ModelRefused when another model would do, else a plain one."""
    return (ModelRefused if is_model_refusal(reason) else AdapterError)(f"{prefix}: {reason}")


class AdapterNotAvailable(AdapterError):
    """The adapter is not implemented or not configured on this machine."""


class AgentAdapter(Protocol):
    name: str

    async def check_health(self) -> dict[str, Any]: ...

    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str: ...

    def stream_events(self, session_id: str) -> AsyncIterator[dict[str, Any]]: ...

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None: ...

    # Optional: adapters that can tell whether a permission request is still waiting implement
    #   def permission_pending(self, session_id: str, request_id: str) -> bool
    # so the platform stops waiting for a human once the agent has withdrawn the request.

    async def cancel_run(self, session_id: str) -> None: ...

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None: ...
