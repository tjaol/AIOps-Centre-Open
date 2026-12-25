import asyncio
from typing import Any

from fastapi import APIRouter
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.adapters.claude import ACCOUNT_ENV_RE
from app.api.deps import DB
from app.config import get_settings
from app.models import CAPABILITIES, AgentAssignment, AgentInstance, AgentRun, Review
from app.schemas import AgentIn, AgentModelIn, AgentOut, AgentPatch, AgentPlanIn, ModelFeedbackIn
from app.services import agent_health
from app.services.assignment import active_run_count, parse_work_hours
from app.services.audit import audit
from app.services.errors import Conflict, DomainError, NotFound
from app.services.seed import CLAUDE_B, DEFAULT_AGENTS, OPTIONAL_AGENTS

BUILT_IN = {a[0] for a in [*DEFAULT_AGENTS, *OPTIONAL_AGENTS, CLAUDE_B]}

# Real adapters a provider may use besides the Mock.
REAL_ADAPTER = {"claude_code": "claude_code", "codex": "codex", "local": "local_llm", "acp": "acp"}
CONFIG_KEYS = {"model", "max_turns", "max_budget_usd", "effort", "sandbox", "cli_path", "binary",
               "codex_home", "config_overrides", "assume_authenticated", "base_url",
               "command", "pass_env", "credential_env", "config_dir", "daily_token_limit", "work_hours"}

def validate_account_config(config: dict, provider: str = "") -> None:
    """ADR-061: credential_env holds a variable *name* (never a token); config_dir an absolute path.
    ADR-200: model is a plain model name; effort one of the provider's levels."""
    from app.services import agent_models
    from app.services.preferred import model_name

    if config.get("model") not in (None, ""):
        try:
            model_name(config["model"])
        except ValueError as e:
            raise DomainError(f"model {e}", code="invalid") from e
    if config.get("effort") not in (None, "") and provider:
        try:
            agent_models.effort_value(provider, config["effort"])
        except ValueError as e:
            raise DomainError(str(e), code="invalid") from e
    name = config.get("credential_env")
    if name not in (None, "") and not (isinstance(name, str) and ACCOUNT_ENV_RE.match(name)):
        raise DomainError("credential_env must be a variable name like CLAUDE_CODE_OAUTH_TOKEN_B "
                          "(the token itself goes in .env)", code="invalid")
    cap = config.get("daily_token_limit")
    if cap not in (None, "") and not (isinstance(cap, int) and not isinstance(cap, bool) and cap >= 0):
        raise DomainError("daily_token_limit must be a whole number of tokens (0 = no own limit)", code="invalid")
    hours = config.get("work_hours")
    if hours not in (None, "") and parse_work_hours(hours) is None:
        raise DomainError("work_hours must look like 22:00-08:00 (empty = any time)", code="invalid")
    path = config.get("config_dir")
    if path not in (None, "") and not (isinstance(path, str) and path.startswith("/") and ".." not in path):
        raise DomainError("config_dir must be an absolute path", code="invalid")


router = APIRouter(prefix="/agents", tags=["agents"])


def _out(db: Session, a: AgentInstance) -> AgentOut:
    out = AgentOut.model_validate(a)
    out.active_runs = active_run_count(db, a.id)
    return out


@router.get("", response_model=list[AgentOut])
def list_agents(db: Session = DB) -> list[AgentOut]:
    return [_out(db, a) for a in db.scalars(select(AgentInstance).order_by(AgentInstance.id))]


@router.get("/main-developer")
def main_developer(project_id: int | None = None, db: Session = DB) -> dict[str, Any]:
    """ADR-164: the main developer in force (project's own, else the platform's), its model, and whether it
    can take new work right now; when it cannot, `why` says so and new tasks go to the automatic pick."""
    from app.services import preferred

    return preferred.status(db, project_id)


@router.get("/models")
def agent_models_view(db: Session = DB) -> dict[str, Any]:
    """ADR-200: each Claude Code / Codex agent's own model and thinking effort (Settings page), the suggested
    lists, and the platform's main-developer model (it wins over the agent's own for development runs)."""
    from app.services import account_models, agent_models, preferred, quota, runtime_settings

    levels = runtime_settings.get(db, "model_auto_model_levels")
    main = preferred.resolve(db, None)
    rows = db.scalars(select(AgentInstance).where(AgentInstance.provider_id.in_(agent_models.PROVIDERS))
                      .order_by(AgentInstance.id))
    return {
        "catalog": agent_models.catalog(),
        "main_developer": {"agent": main["agent"], "model": main["model"]},
        # ADR-210: who takes over when an agent hits a limit (any / same_provider / off); PATCH /settings changes it.
        "limit_failover": runtime_settings.get(db, "limit_failover"),
        "limit_failover_agents": runtime_settings.get(db, "limit_failover_agents"),
        # ADR-220: hand out work by each Claude account's real plan quota, and the reserve kept for light work
        "quota_dispatch": runtime_settings.get(db, "quota_dispatch"),
        "quota_reserve_pct": runtime_settings.get(db, "quota_reserve_pct"),
        "agents": [{"id": a.id, "display_name": a.display_name, "provider_id": a.provider_id,
                    "adapter": a.adapter, "enabled": a.enabled,
                    "model": str((a.config_json or {}).get("model") or ""),
                    "effort": str((a.config_json or {}).get("effort") or ""),
                    # ADR-215: the models this agent's own account lists (or the built-in suggestions)
                    "account": account_models.view(a, levels),
                    "quota": quota.view(db, a)} for a in rows],
    }


@router.get("/model-auto")
def model_auto_view(days: int = 30, db: Session = DB) -> dict[str, Any]:
    """ADR-215: the automatic model choice: its settings, each model's correctness and tokens per role, what
    the platform concluded from its own picks, and the latest picks with the owner's feedback."""
    from app.services import model_auto

    return model_auto.page(db, max(1, min(days, 365)))


@router.get("/model-auto/report")
def model_report(days: int = 7, db: Session = DB) -> dict[str, Any]:
    """ADR-216: the models compared over the last `days` (correctness, rework, cost, best value), with Markdown."""
    from app.services import model_auto

    return model_auto.report(db, max(1, min(days, 365)))


@router.post("/model-auto/feedback/{run_id}")
def model_feedback(run_id: int, body: ModelFeedbackIn, db: Session = DB) -> dict[str, Any]:
    """ADR-215: good / too_weak / too_strong on the model one run was given; it counts in later picks."""
    from app.auth.token import current_actor
    from app.services import model_auto

    row = model_auto.set_feedback(db, run_id, body.feedback.strip(), body.note, current_actor.get() or "admin")
    return {"run_id": row.run_id, "feedback": row.feedback, "note": row.feedback_note}


@router.get("/{agent_id}/models")
def account_models_view(agent_id: str, db: Session = DB) -> dict[str, Any]:
    """ADR-215: the models this agent's account can use, as last read from the account."""
    from app.services import account_models, runtime_settings

    return account_models.view(_get(db, agent_id), runtime_settings.get(db, "model_auto_model_levels"))


@router.post("/{agent_id}/models/refresh")
def account_models_refresh(agent_id: str, db: Session = DB) -> dict[str, Any]:
    """ADR-215: ask the account again (Claude Code's own model list / Codex `model/list`; no tokens used)."""
    from app.services import account_models, runtime_settings

    agent = _get(db, agent_id)
    account_models.refresh(db, agent)
    audit(db, action="agent.models_read", target_type="agent", target_id=agent.id,
          after={"count": len((agent.models_json or {}).get("models") or []),
                 "error": (agent.models_json or {}).get("error", "")})
    return account_models.view(agent, runtime_settings.get(db, "model_auto_model_levels"))


@router.post("/{agent_id}/quota/refresh")
def quota_refresh(agent_id: str, db: Session = DB) -> dict[str, Any]:
    """ADR-246: read this account's plan quota now instead of at the next check (no prompt goes to the model).
    When the account does not answer, `probe_error` says why and the last reading stays."""
    from app.services import quota

    agent = _get(db, agent_id)
    if not quota.readable(agent) or not agent.enabled:
        raise DomainError("only an enabled, real Claude Code or Codex agent has a plan quota to read", code="invalid")
    db.commit()   # nothing stays open while the account answers (up to 45 s)
    quota.probe(agent_id)
    db.refresh(agent)
    return quota.view(db, agent) or {}


@router.put("/{agent_id}/model")
def set_agent_model(agent_id: str, body: AgentModelIn, db: Session = DB) -> dict[str, str]:
    """ADR-200: set (or clear with "") one agent's model and thinking effort; the next run uses them."""
    from app.services import agent_models
    from app.services.preferred import model_name

    agent = _get(db, agent_id)
    if agent.provider_id not in agent_models.PROVIDERS:
        raise DomainError(f"provider {agent.provider_id}: set its model in the Agent centre", code="invalid")
    try:
        model = model_name(body.model)
        effort = agent_models.effort_value(agent.provider_id, body.effort)
    except ValueError as e:
        raise DomainError(str(e), code="invalid") from e
    before = dict(agent.config_json or {})
    config = {k: v for k, v in before.items() if k not in ("model", "effort")}
    config.update({k: v for k, v in (("model", model), ("effort", effort)) if v})
    agent.config_json = config
    db.flush()
    audit(db, action="agent.model", target_type="agent", target_id=agent.id,
          before={"model": before.get("model", ""), "effort": before.get("effort", "")},
          after={"model": model, "effort": effort})
    return {"model": model, "effort": effort}


@router.put("/{agent_id}/plan")
def set_agent_plan(agent_id: str, body: AgentPlanIn, db: Session = DB) -> dict[str, Any]:
    """ADR-263: which plan this Claude account is on ("" = whatever the account reports, if it does)."""
    from app.services import account_models, runtime_settings

    agent = _get(db, agent_id)
    plan = body.plan.strip().lower()
    if agent.provider_id != "claude_code":
        raise DomainError(f"provider {agent.provider_id} reports its plan itself", code="invalid")
    if plan and plan not in account_models.PLANS:
        raise DomainError(f"plan must be one of {', '.join(account_models.PLANS)}, or empty", code="invalid")
    before = dict(agent.config_json or {})
    agent.config_json = {**{k: v for k, v in before.items() if k != "plan"}, **({"plan": plan} if plan else {})}
    db.flush()
    audit(db, action="agent.plan", target_type="agent", target_id=agent.id,
          before={"plan": before.get("plan", "")}, after={"plan": plan})
    return account_models.view(agent, runtime_settings.get(db, "model_auto_model_levels"))


def _get(db: Session, agent_id: str) -> AgentInstance:
    agent = db.get(AgentInstance, agent_id)
    if agent is None:
        raise NotFound("agent not found")
    return agent


@router.get("/{agent_id}/health")
def health(agent_id: str, fresh: bool = False, db: Session = DB) -> dict:
    """`fresh`: ask its program again, also when it answered within the last minute (agent_health)."""
    agent = _get(db, agent_id)
    result = asyncio.run(agent_health.check(agent, fresh=fresh))
    ok = result.get("status") == "healthy"
    fallback = get_settings().real_agent_fallback == "mock" and agent.adapter != "mock"
    agent.health = "healthy" if ok else ("degraded" if fallback else "unhealthy")
    agent.health_detail = str(result.get("detail", ""))[:1000]
    if result.get("version"):
        agent.version = str(result["version"])[:100]
    return {"agent_id": agent.id, "adapter": agent.adapter, "health": agent.health,
            "fallback": "mock" if (fallback and not ok) else None, **result}


@router.post("", response_model=AgentOut, status_code=201)
def create_agent(body: AgentIn, db: Session = DB) -> AgentOut:
    """Add another account of a provider, e.g. a third Claude login (ADR-129). Starts disabled on the Mock."""
    if db.get(AgentInstance, body.id) is not None:
        raise Conflict(f"agent id {body.id} is taken", code="conflict")
    unknown = set(body.config_json) - CONFIG_KEYS
    if unknown:
        raise DomainError(f"unknown config keys {sorted(unknown)}; credentials never go here", code="invalid")
    validate_account_config(body.config_json, body.provider_id)
    agent = AgentInstance(
        id=body.id, provider_id=body.provider_id, display_name=body.display_name.strip(), adapter="mock",
        enabled=False, capabilities=list(body.capabilities if body.capabilities is not None else CAPABILITIES),
        max_concurrency=body.max_concurrency, health="unknown", config_json=body.config_json,
        health_detail="new: set it up, switch to the real adapter and enable it",
    )
    db.add(agent)
    db.flush()
    audit(db, action="agent.create", target_type="agent", target_id=agent.id,
          after=body.model_dump())
    return _out(db, agent)


@router.delete("/{agent_id}", status_code=204)
def delete_agent(agent_id: str, db: Session = DB) -> None:
    """Remove an agent that has never run (ADR-129). One with history is kept, so its runs and reviews still
    say who did them; disable it instead. The built-in agents come back on restart, so they are only disabled."""
    agent = _get(db, agent_id)
    if agent_id in BUILT_IN:
        raise Conflict("built-in agents cannot be deleted; switch it off instead", code="built_in")
    used = (db.scalar(select(AgentRun.id).where(AgentRun.agent_instance_id == agent_id).limit(1))
            or db.scalar(select(Review.id).where(or_(Review.reviewer_agent_id == agent_id,
                                                     Review.developer_agent_id == agent_id)).limit(1)))
    if used:
        raise Conflict("this agent has run work; it is kept for the history. Switch it off instead", code="in_use")
    for row in db.scalars(select(AgentAssignment).where(AgentAssignment.agent_instance_id == agent_id)):
        db.delete(row)
    audit(db, action="agent.delete", target_type="agent", target_id=agent_id,
          before={"provider_id": agent.provider_id, "display_name": agent.display_name})
    db.delete(agent)


@router.patch("/{agent_id}", response_model=AgentOut)
def patch_agent(agent_id: str, body: AgentPatch, db: Session = DB) -> AgentOut:
    agent = _get(db, agent_id)
    before = {"enabled": agent.enabled, "max_concurrency": agent.max_concurrency,
              "capabilities": agent.capabilities, "allowed_projects": agent.allowed_projects,
              "adapter": agent.adapter, "config_json": agent.config_json}
    changes = body.model_dump(exclude_unset=True)
    if changes.get("adapter") not in (None, "mock", REAL_ADAPTER.get(agent.provider_id)):
        raise DomainError(f"provider {agent.provider_id} cannot use adapter {changes['adapter']}", code="invalid")
    if changes.get("config_json") is not None:
        unknown = set(changes["config_json"]) - CONFIG_KEYS
        if unknown:
            raise DomainError(f"unknown config keys {sorted(unknown)}; credentials never go here", code="invalid")
        validate_account_config(changes["config_json"], agent.provider_id)
    if "adapter" in changes and changes["adapter"] != agent.adapter:
        # Health is unknown until the next check for the new adapter.
        agent.health = "unknown"
        agent.health_detail = ""
    for key, value in changes.items():
        setattr(agent, key, value)
    db.flush()
    audit(db, action="agent.update", target_type="agent", target_id=agent.id, before=before,
          after=body.model_dump(exclude_unset=True))
    return _out(db, agent)
