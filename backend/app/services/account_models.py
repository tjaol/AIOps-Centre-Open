"""ADR-215: the models each agent's own account can use, read from the account.

Claude Code and Codex both list the models of the logged-in account themselves (Claude Code: the SDK's server
info, the same list as /model; Codex: the app-server's `model/list`). The platform reads that list (no prompt is
sent, so no tokens are used), keeps it on the agent (`models_json`) and offers it wherever a model is picked.
Before a list was ever read, or when reading fails (Mock adapter, not logged in), the built-in suggestions of
ADR-200 are shown instead and the page says so.

Each model also gets a level (档位) from 1 (cheapest) to 4 (strongest): a guess from its name, description and
listed price that the owner can change (`model_auto_tiers`); 0 means "never pick it automatically".

ADR-263: the accounts of one provider differ (Claude A on Max, Claude B on Pro), so what an account may use is kept
per agent. The plan is the owner's word (`config_json.plan`), else what the account reports (Codex does, Claude Code
with a login token, CLAUDE_CODE_OAUTH_TOKEN, does not), else the one in the agent's name: "Claude B (Pro)".
`blocked` on a model says why this account does not get it:
"refused" (a run asked for it and the provider said no; remembered for REFUSED_FOR) or "credits" (the list says it
costs usage credits and the plan is a small one). The list's "Requires usage credits" alone blocks nothing: Claude
Code writes it for every account, whatever its plan (seen on both of the owner's accounts on 2026-12-23).
A blocked model has level 0, whatever level the owner
gave it: that setting is per provider, not per account.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.models import AgentInstance
from app.services import agent_models
from app.services.redact import redact_text

READ_TIMEOUT = 45.0
REFRESH_AFTER = timedelta(hours=24)
RETRY_AFTER = timedelta(hours=1)   # after a failed read
LEVELS = (1, 2, 3, 4)
PLANS = ("free", "pro", "max", "ultra", "team", "enterprise", "api")   # what the owner can say a Claude account is on
SMALL_PLANS = ("free", "pro")   # models that cost usage credits are not part of these
REFUSED_FOR = timedelta(hours=24)   # then it is asked again: a plan can be upgraded

# Family names, cheapest to strongest, as the two providers name them in December 2026.
_NAME_LEVEL = (
    (("haiku", "luna", "mini", "nano", "lite", "flash"), 1),
    (("sonnet", "terra"), 2),
    (("opus", "sol"), 3),
    (("fable", "astra"), 4),
)
_PRICE = re.compile(r"\$(\d+(?:\.\d+)?)\s*/\s*\$(\d+(?:\.\d+)?)\s*per\s*Mtok", re.I)
_CREDITS = re.compile(r"\b(requires?|needs?) (extra )?usage credits|usage credits required", re.I)
_OLD = re.compile(r"\b(legacy|previous generation|deprecated)\b", re.I)


def price(description: str) -> tuple[float, float] | None:
    """(input, output) US dollars per million tokens when the account's list states it ("$4/$20 per Mtok")."""
    m = _PRICE.search(description or "")
    return (float(m.group(1)), float(m.group(2))) if m else None


def guess_level(value: str, description: str = "") -> int:
    name = (value or "").lower()
    for words, level in _NAME_LEVEL:
        if any(w in name for w in words):
            return level
    text = (description or "").lower()
    if "most capable" in text:
        return 4
    if any(w in text for w in ("affordable", "fastest", "easier tasks", "simpler tasks")):
        return 1
    return 2


def _decorate(provider: str, m: dict[str, Any], overrides: dict[str, int],
              trial: dict[str, Any] | None = None, refused: tuple[str, ...] = (),
              small_plan: bool = False) -> dict[str, Any]:
    value = str(m["value"])
    description = str(m.get("description") or "")
    guessed = guess_level(str(m.get("resolved") or value) if value == "default" else value, description)
    cost = price(description)
    old = bool(_OLD.search(description))
    # Not for automatic picking unless the owner says so: the "default" alias (it is another row's model), the
    # 1M-context variants (billed differently) and models the provider itself calls legacy.
    skip = value == "default" or "[" in value or old
    key = f"{provider}:{value}"
    blocked = ("refused" if any(same_model(value, r) or r == m.get("resolved") for r in refused)
               else "credits" if small_plan and _CREDITS.search(description) else "")
    level = 0 if blocked else overrides[key] if key in overrides else (0 if skip else guessed)
    return {
        "value": value, "name": str(m.get("name") or value), "description": description,
        "resolved": str(m.get("resolved") or ""), "efforts": list(m.get("efforts") or []),
        "is_default": bool(m.get("is_default")), "legacy": old,
        "blocked": blocked,
        "level": level, "level_guess": 0 if skip else guessed, "level_set": key in overrides,
        "price_in": cost[0] if cost else None, "price_out": cost[1] if cost else None,
        # ADR-216: "" / trying / passed / failed, for a model that appeared after the first read
        "trial": str(((trial or {}).get(value) or {}).get("state") or ""),
    }


def builtin(provider: str) -> list[dict[str, Any]]:
    return [{"value": v, "name": v, "description": label if label != v else ""}
            for v, label in agent_models.CATALOG.get(provider, {}).get("models", [])]


def view(agent: AgentInstance, overrides: dict[str, int] | None = None) -> dict[str, Any]:
    """{"source": "account" | "builtin", "models": [...], "fetched_at", "error"} for one agent."""
    stored = agent.models_json or {}
    listed = [m for m in stored.get("models") or [] if isinstance(m, dict) and m.get("value")]
    source = "account" if listed else "builtin"
    rows = listed or builtin(agent.provider_id)
    refused = tuple(live_refusals(stored))
    own = str((agent.config_json or {}).get("plan") or "")
    plan = plan_label(own or str(stored.get("plan") or "") or plan_in_name(agent.display_name))
    small = agent.provider_id == "claude_code" and plan.lower() in SMALL_PLANS
    return {
        "agent_id": agent.id, "provider_id": agent.provider_id, "source": source,
        "models": [_decorate(agent.provider_id, m, overrides or {}, stored.get("trial"), refused, small)
                   for m in rows],
        "fetched_at": stored.get("fetched_at") or None, "error": str(stored.get("error") or ""),
        "plan": plan, "plan_set": own,
    }


def plan_in_name(name: str) -> str:
    """The platform and the owner write an account's plan behind its name: "Claude B (Pro)", "Claude B（Pro）"."""
    m = re.search(r"[(（]\s*([A-Za-z]+)\s*[)）]\s*$", name or "")
    return m.group(1).lower() if m and m.group(1).lower() in PLANS else ""


def plan_label(plan: str) -> str:
    """The plan as people write it: "pro" / "Claude Pro" -> "Pro", "self_serve_business" -> "Self Serve Business"."""
    words = re.sub(r"^(claude|chatgpt)[ _-]+", "", plan.strip(), flags=re.I).replace("_", " ").split()
    return " ".join(w[:1].upper() + w[1:] for w in words)[:60]


# ------------------------------------------------------------------ ADR-263: models this account may not use
def _family(value: str) -> tuple[str, str]:
    """("fable", "[1m]") for claude-fable-5-2[1m]; ("", ...) for a name that is not one of Claude's families."""
    name, bracket, rest = (value or "").lower().partition("[")
    return next((w for w in ("fable", "opus", "sonnet", "haiku") if w in name), ""), bracket + rest


def same_model(a: str, b: str) -> bool:
    """One model under two names: "fable" is the newest claude-fable-…. The 1M-context variant is another one (it
    can need credits while the plain model does not)."""
    if a == b:
        return True
    fa, fb = _family(a), _family(b)
    return bool(fa[0]) and fa == fb and fa[0] in (a.lower().partition("[")[0], b.lower().partition("[")[0])


def live_refusals(stored: dict[str, Any] | None, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for model, info in ((stored or {}).get("refused") or {}).items():
        try:
            if (now or datetime.now(UTC)) - datetime.fromisoformat(str(info["at"])) < REFUSED_FOR:
                out[model] = info
        except (KeyError, TypeError, ValueError):
            continue
    return out


def is_refused(agent: AgentInstance, model: str) -> bool:
    return any(same_model(model or "default", r) for r in live_refusals(agent.models_json))


def note_refused(session: Session, agent_id: str, model: str, error: str) -> None:
    """The provider just said this account may not use `model` ("" = its default)."""
    row = session.get(AgentInstance, agent_id, with_for_update=True, populate_existing=True)
    if row is None:
        return
    stored = row.models_json or {}
    row.models_json = {**stored, "refused": {**live_refusals(stored), model or "default": {
        "at": datetime.now(UTC).isoformat(), "error": redact_text(error)[:300]}}}
    session.flush()


def instead(session: Session, agent: AgentInstance, model: str) -> str:
    """What this account uses in place of a model it was refused: its best one that is not stronger than that,
    else its cheapest; "" (the account's default) when the list offers nothing."""
    from app.services import runtime_settings

    rows = [m for m in view(agent, runtime_settings.get(session, "model_auto_model_levels"))["models"] if m["level"]]
    if not rows:
        return ""
    want = guess_level(model) if model else 3
    below = [m for m in rows if m["level"] <= want]
    best = max(m["level"] for m in below) if below else min(m["level"] for m in rows)
    return str(next(m["value"] for m in rows if m["level"] == best))


def store(row: AgentInstance, fresh: dict[str, Any], *, forget_refused: bool = False) -> None:
    """Keep a list that was just read, with the refusals noted meanwhile. The owner's own "read again" forgets
    them (the plan may have been upgraded)."""
    fresh = {k: v for k, v in fresh.items() if k != "refused"}
    kept = {} if forget_refused else live_refusals(row.models_json)
    row.models_json = {**fresh, **({"refused": kept} if kept else {})}


def readable(agent: AgentInstance) -> bool:
    """Only a real Claude Code / Codex adapter can ask an account for its models."""
    return agent.adapter in agent_models.PROVIDERS and agent.adapter == agent.provider_id


def due(agent: AgentInstance, now: datetime | None = None) -> bool:
    """Never read, or read more than a day ago (an hour after a failed read)."""
    if not readable(agent):
        return False
    stored = agent.models_json or {}
    at = stored.get("fetched_at")
    if not at:
        return True
    try:
        age = (now or datetime.now(UTC)) - datetime.fromisoformat(str(at))
    except ValueError:
        return True
    return age > (RETRY_AFTER if stored.get("error") else REFRESH_AFTER)


async def read(agent: AgentInstance) -> dict[str, Any]:
    """Ask the account. Returns what to store in `models_json`; a failure keeps the last good list."""
    from app.adapters.registry import get_adapter

    now = datetime.now(UTC).isoformat()
    before = dict(agent.models_json or {})
    if not readable(agent):
        return {**before, "fetched_at": now,
                "error": "only an agent on its real Claude Code / Codex adapter can read its account's models"}
    try:
        adapter = get_adapter(agent)
        models = await asyncio.wait_for(adapter.list_models(), READ_TIMEOUT)   # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - any failure of the CLI is shown to the owner, never raised into a run
        detail = "timed out" if isinstance(exc, TimeoutError) else redact_text(str(exc))[:300]
        return {**before, "fetched_at": now, "error": f"{type(exc).__name__}: {detail}"}
    if not models:
        return {**before, "fetched_at": now, "error": "the account returned an empty model list"}
    # ADR-216: remember which models were seen before, so one that appears later can be tried first.
    values = [str(m["value"]) for m in models]
    known = before.get("known")
    trial = dict(before.get("trial") or {})
    if isinstance(known, list):
        for v in values:
            if v not in known and v not in trial:
                trial[v] = {"since": now, "state": "trying"}
    return {"models": models, "fetched_at": now, "error": "", "trial": trial,
            "plan": str(getattr(adapter, "plan", "") or "")[:60],
            "known": sorted(set(values) | set(known if isinstance(known, list) else []))}


def refresh(session: Session, agent: AgentInstance) -> dict[str, Any]:
    store(agent, asyncio.run(read(agent)), forget_refused=True)
    session.flush()
    return agent.models_json


def canonical(models: list[dict[str, Any]], name: str) -> str:
    """The name a run's model goes by in the statistics: the account list's own short value when the CLI
    reported the full id (claude-opus-5-5 -> opus), so a model is one row whichever way it was asked for."""
    n = (name or "").strip()
    if not n:
        return ""
    for m in models:   # the short alias first: "opus" and "claude-opus-5-5" are one model
        if m.get("resolved") == n and m["value"] not in ("default", n):
            return str(m["value"])
    for m in models:
        if m["value"] == n and n != "default":
            return n
    for m in models:
        if m["value"] == n and m.get("resolved"):   # "default" -> what it resolves to
            return canonical([x for x in models if x["value"] != "default"], str(m["resolved"]))
    return n
