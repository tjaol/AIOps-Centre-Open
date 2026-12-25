"""Settings the admin may change from the browser (ADR-025).

Only the keys in EDITABLE can be changed here. Each one starts from its .env value; a saved value
(table app_settings) wins until it is reset. Everything else stays in .env on purpose: secrets,
sandbox switches and limits that should need a restart and a shell to change.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppSetting
from app.services.audit import audit
from app.services.errors import Invalid

# A hostname, optionally with a leading "*." for its subdomains. No scheme, port, path or bare "*".
_DOMAIN = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
MAX_DOMAINS = 50


def _retention(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be a whole number of days")
    if value != 0 and not 7 <= value <= 3650:
        raise ValueError("must be 0 (keep forever) or between 7 and 3650 days")
    return value


def _cap(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be a whole number")
    if not 0 <= value <= 50:
        raise ValueError("must be between 0 (no cap) and 50")
    return value


def _retries(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be a whole number")
    if not 0 <= value <= 5:
        raise ValueError("must be between 0 (off) and 5")
    return value


def push_time(value: Any) -> str:
    """"" (off) or HH:MM, 24-hour (ADR-100)."""
    if not isinstance(value, str):
        raise ValueError("must be a time like 08:00, or empty for off")
    v = value.strip()
    if v and not re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", v):
        raise ValueError("must be a time like 08:00 (24-hour), or empty for off")
    return v


def quiet_hours(value: Any) -> str:
    """"" (off) or a window such as 23:00-07:30 (ADR-117)."""
    from app.services.assignment import parse_work_hours

    if not isinstance(value, str):
        raise ValueError("must look like 23:00-07:30, or empty for off")
    v = value.strip()
    if v and parse_work_hours(v) is None:
        raise ValueError("must look like 23:00-07:30, or empty for off")
    return v


def _seconds(low: int, high: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("must be a whole number of seconds")
        if not low <= value <= high:
            raise ValueError(f"must be between {low} and {high} seconds")
        return value
    return check


def flag(value: Any) -> bool:
    if isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off", ""):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if not isinstance(value, bool):
        raise ValueError("must be true or false")
    return value


def time_zone(value: Any) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a time zone such as Asia/Shanghai")
    try:
        ZoneInfo(value.strip())
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown time zone: {value!r} (use a name such as Asia/Shanghai or UTC)") from e
    return value.strip()


def token_budget(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be a whole number of tokens")
    if not 0 <= value <= 1_000_000_000:
        raise ValueError("must be between 0 (no budget) and 1,000,000,000")
    return value


def cost_budget(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("must be a number of US dollars")
    if not 0 <= value <= 100_000:
        raise ValueError("must be between 0 (no budget) and 100000")
    return float(value)


def parse_domains(value: Any) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        raise ValueError("must be a list of domains")
    out: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError("must be a list of domains")
        d = raw.strip().lower().rstrip(".")
        if not d:
            continue
        if not _DOMAIN.match(d):
            raise ValueError(f"not a domain: {raw!r} (use example.com or *.example.com, no scheme or path)")
        if d not in out:
            out.append(d)
    if len(out) > MAX_DOMAINS:
        raise ValueError(f"at most {MAX_DOMAINS} domains")
    return out


LIMIT_FAILOVER = ("any", "same_provider", "off")


def limit_failover(value: Any) -> str:
    """ADR-210: who may take over a step when its agent hits a limit."""
    if not isinstance(value, str) or value.strip() not in LIMIT_FAILOVER:
        raise ValueError("must be any, same_provider or off")
    return value.strip()


def agent_list(value: Any) -> list[str]:
    """ADR-210: agent ids in the owner's order, at most 20, no repeats ([] = none picked)."""
    if isinstance(value, str):
        value = [v for v in value.split(",") if v.strip()]
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("must be a list of at most 20 agent ids")
    out: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw.strip()):
            raise ValueError(f"not an agent id: {raw!r}")
        if raw.strip() not in out:
            out.append(raw.strip())
    return out


def approval_policy(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in ("none", "major_only", "all"):
        raise ValueError("must be none, major_only or all")
    return value.strip()


def rehearsal_mode(value: Any) -> str:
    """ADR-183: off, or shadow (rehearse every task before it starts and only record what it predicts)."""
    if not isinstance(value, str) or value.strip() not in ("off", "shadow"):
        raise ValueError("must be off or shadow")
    return value.strip()


def _threshold(high: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("must be a whole number")
        if not 0 <= value <= high:
            raise ValueError(f"must be between 0 (off) and {high}")
        return value
    return check


def agent_id(value: Any) -> str:
    """"" (the human decides), "auto" (an agent that did not write the code, ADR-132) or an agent id (ADR-131)."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{0,64}", value.strip()):
        raise ValueError("must be an agent id such as claude-code-01, or empty for none")
    return value.strip()


def target_env(value: Any) -> str:
    """ADR-153: a plain-language description of the owner's machine, at most 1000 characters."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must describe the machine, e.g. Windows 11 + WSL2 Ubuntu 24.04, normal user")
    v = " ".join(value.split())
    if len(v) > 1000:
        raise ValueError("at most 1000 characters")
    return v


WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")


def _whisper_model(value: Any) -> str:
    if value not in WHISPER_MODELS:
        raise ValueError("must be one of " + ", ".join(WHISPER_MODELS))
    return str(value)


def _proxy(value: Any) -> str:
    """"" (none) or a proxy address such as http://host.docker.internal:7890 or socks5://127.0.0.1:1080."""
    if not isinstance(value, str):
        raise ValueError("must be a proxy address or empty")
    v = value.strip()
    if v and not re.fullmatch(r"(https?|socks5h?|socks4a?)://[^\s/]+(:\d{1,5})?/?", v):
        raise ValueError("must look like http://host.docker.internal:7890 (or socks5://...), or empty")
    return v


def _hf_model(value: Any) -> str:
    """A Hugging Face model id the vision server can load, e.g. Qwen/Qwen3-VL-8B-Instruct."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][\w.\-]{0,95}/[\w.\-]{1,96}", value.strip()):
        raise ValueError("must be a Hugging Face model id such as Qwen/Qwen3-VL-8B-Instruct")
    return value.strip()


def _ollama_model(value: Any) -> str:
    """An Ollama model tag, e.g. qwen3-vl:8b-instruct-q8_0."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][\w.\-/]{0,80}(:[\w.\-]{1,60})?", value.strip()):
        raise ValueError("must be an Ollama model tag such as qwen3-vl:8b-instruct-q8_0")
    return value.strip()


def _between(low: int, high: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"must be a whole number between {low} and {high}")
        return value
    return check


def _preferred_agent(value: Any) -> str:
    from app.services.preferred import agent_ref

    return agent_ref(value)


def _preferred_model(value: Any) -> str:
    from app.services.preferred import model_name

    return model_name(value)


def _preferred_share(value: Any) -> int:
    from app.services.preferred import share

    return share(value)


def _model_auto(name: str) -> Callable[[Any], Any]:
    def check(value: Any) -> Any:
        from app.services import model_auto  # it imports this module

        return getattr(model_auto, name)(value)
    return check


def _idle_sleep(value: Any) -> str:
    from app.services.idle import level_name

    return level_name(value)


@dataclass(frozen=True)
class Editable:
    env_name: str
    validate: Callable[[Any], Any]


EDITABLE: dict[str, Editable] = {
    "idle_sleep": Editable("idle_sleep", _idle_sleep),   # ADR-254
    "log_retention_days": Editable("log_retention_days", _retention),
    "agent_network_allowlist": Editable("agent_network_allowlist", parse_domains),
    "project_max_active_runs": Editable("project_max_active_runs", _cap),
    "global_max_active_runs": Editable("global_max_active_runs", _cap),
    "task_token_budget": Editable("task_token_budget", token_budget),
    "task_cost_budget_usd": Editable("task_cost_budget_usd", cost_budget),
    "task_auto_retries": Editable("task_auto_retries", _retries),
    "digest_push_at": Editable("digest_push_at", push_time),
    "digest_timezone": Editable("digest_timezone", time_zone),
    "digest_weekly_monday": Editable("digest_weekly_monday", flag),
    "push_quiet_hours": Editable("push_quiet_hours", quiet_hours),
    # ADR-129: moved here from .env-only, so they can be changed without a restart.
    "require_plan_approval": Editable("require_plan_approval", flag),
    "run_timeout_seconds": Editable("run_timeout_seconds", _seconds(60, 86_400)),
    "tool_approval_timeout_seconds": Editable("tool_approval_timeout_seconds", _seconds(30, 86_400)),
    "daily_token_limit_claude_code": Editable("daily_token_limit_claude_code", token_budget),
    "daily_token_limit_codex": Editable("daily_token_limit_codex", token_budget),
    "daily_cost_limit_usd": Editable("daily_cost_limit_usd", cost_budget),
    # ADR-130: only major versions wait for a human.
    "approval_policy": Editable("approval_policy", approval_policy),
    "major_breakdown": Editable("major_breakdown", flag),
    "major_changed_files": Editable("major_changed_files", _threshold(10_000)),
    "major_changed_lines": Editable("major_changed_lines", _threshold(1_000_000)),
    "major_deleted_files": Editable("major_deleted_files", _threshold(10_000)),
    # ADR-131: an agent decides approvals in the human's place; "" = the human.
    "approval_delegate_agent": Editable("approval_delegate_agent", agent_id),
    # ADR-132: when review rounds run out, the platform adds rounds by itself before asking a person,
    # and a person's "one more try" grants several rounds.
    "auto_extra_review_cycles": Editable("auto_extra_review_cycles", _threshold(10)),
    "escalation_extra_cycles": Editable("escalation_extra_cycles", _between(1, 10)),
    # ADR-176: the incubator's master switch (default off).
    "incubator_enabled": Editable("incubator_enabled", flag),
    # ADR-186: automatic upgrade of the owner's install after a merge (default off).
    "auto_upgrade_enabled": Editable("auto_upgrade_enabled", flag),
    # ADR-148: the incubator's caps.
    "incubator_max_active": Editable("incubator_max_active", _threshold(50)),
    "incubator_project_token_budget": Editable("incubator_project_token_budget", token_budget),
    "incubator_graduate_score": Editable("incubator_graduate_score", _between(50, 100)),
    "incubator_freeze_days": Editable("incubator_freeze_days", _between(1, 365)),
    # ADR-149: the nightly idea round.
    "incubator_ideas_at": Editable("incubator_ideas_at", push_time),
    "incubator_min_idea_score": Editable("incubator_min_idea_score", _between(0, 100)),
    "incubator_daily_new": Editable("incubator_daily_new", _threshold(10)),
    # ADR-150: the trial → evaluate → iterate loop.
    "incubator_night_only": Editable("incubator_night_only", flag),
    "incubator_max_rounds": Editable("incubator_max_rounds", _threshold(50)),
    "incubator_auto_iterate": Editable("incubator_auto_iterate", flag),
    # ADR-190: the incubator's total share of the platform's 24-hour quota.
    "incubator_quota_share": Editable("incubator_quota_share", _threshold(100)),
    "incubator_daily_token_cap": Editable("incubator_daily_token_cap", token_budget),
    # ADR-182: graduation evidence bars.
    "incubator_shadow_hit_pct": Editable("incubator_shadow_hit_pct", _between(0, 100)),
    "incubator_extra_cost_pct": Editable("incubator_extra_cost_pct", _between(0, 100)),
    "rehearsal_mode": Editable("rehearsal_mode", rehearsal_mode),   # ADR-183
    # ADR-265 / ADR-266: ask before the work starts, show it half-way, call when it is done
    "align_first": Editable("align_first", flag),
    "align_wait_minutes": Editable("align_wait_minutes", _between(0, 1440)),
    "midway_preview": Editable("midway_preview", flag),
    "push_answer_after_seconds": Editable("push_answer_after_seconds", _between(0, 3600)),
    "limit_failover": Editable("limit_failover", limit_failover),   # ADR-210
    "limit_failover_agents": Editable("limit_failover_agents", agent_list),
    "quota_dispatch": Editable("quota_dispatch", flag),   # ADR-220
    "quota_reserve_pct": Editable("quota_reserve_pct", _between(0, 50)),
    # ADR-215: automatic model choice.
    "model_auto_profile": Editable("model_auto_profile", _model_auto("profile_value")),
    "model_auto_role_levels": Editable("model_auto_role_levels", _model_auto("role_levels")),
    "model_auto_model_levels": Editable("model_auto_model_levels", _model_auto("model_levels")),
    "model_auto_threshold": Editable("model_auto_threshold", _between(50, 100)),
    "model_auto_min_samples": Editable("model_auto_min_samples", _between(1, 50)),
    "model_auto_explore_pct": Editable("model_auto_explore_pct", _between(0, 50)),
    "model_auto_learn": Editable("model_auto_learn", flag),
    # ADR-216
    "model_auto_difficulty": Editable("model_auto_difficulty", flag),
    "model_auto_quota_pct": Editable("model_auto_quota_pct", _threshold(99)),
    "model_auto_try_new": Editable("model_auto_try_new", flag),
    "model_auto_weekly_report": Editable("model_auto_weekly_report", flag),
    # ADR-140: retrospectives, the experience library and results-based dispatch.
    "learning_enabled": Editable("learning_enabled", flag),
    "ai_reflection": Editable("ai_reflection", flag),
    "distill_ai": Editable("distill_ai", flag),   # ADR-166
    "dispatch_by_results": Editable("dispatch_by_results", flag),
    # ADR-164: the main developer and its model.
    "preferred_developer": Editable("preferred_developer", _preferred_agent),
    "preferred_developer_model": Editable("preferred_developer_model", _preferred_model),
    "preferred_developer_share": Editable("preferred_developer_share", _preferred_share),   # ADR-171
    # ADR-153: deliveries that work on the owner's machine.
    "default_target_env": Editable("default_target_env", target_env),
    "delivery_gate": Editable("delivery_gate", flag),
    "proof_ci": Editable("proof_ci", flag),   # ADR-154
    "proof_gate_merge": Editable("proof_gate_merge", flag),   # ADR-162
    "self_repair": Editable("self_repair", flag),   # ADR-163
    "self_repair_project_id": Editable("self_repair_project_id", _between(0, 1_000_000)),   # ADR-163
    "self_repair_daily_max": Editable("self_repair_daily_max", _between(0, 20)),   # ADR-253
    "self_repair_token_budget": Editable("self_repair_token_budget", token_budget),   # ADR-253
    "ci_autofix_rounds": Editable("ci_autofix_rounds", _retries),   # ADR-156
    "ci_autofix_token_budget": Editable("ci_autofix_token_budget", token_budget),
    "stale_task_hours": Editable("stale_task_hours", _between(0, 720)),   # ADR-180
    # ADR-209: video links
    "video_enabled": Editable("video_enabled", flag),
    "video_transcribe": Editable("video_transcribe", flag),
    "video_whisper_model": Editable("video_whisper_model", _whisper_model),
    "video_max_minutes": Editable("video_max_minutes", _between(1, 600)),
    "video_proxy": Editable("video_proxy", _proxy),
    "video_frames": Editable("video_frames", _between(0, 80)),
    "video_vision_machine": Editable("video_vision_machine", _between(-1, 1_000_000)),
    "video_vision_model": Editable("video_vision_model", _hf_model),
    "video_vision_mac_model": Editable("video_vision_mac_model", _ollama_model),
    "video_gen_prompt": Editable("video_gen_prompt", flag),
    "video_quick_summary": Editable("video_quick_summary", flag),
}


def _default(key: str) -> Any:
    raw = getattr(get_settings(), EDITABLE[key].env_name)
    try:
        return EDITABLE[key].validate(raw)
    except ValueError:
        # A bad value in .env (e.g. DIGEST_TIMEZONE=Shanghai) must not break the settings page.
        return {"digest_push_at": "", "digest_timezone": "UTC", "approval_policy": "major_only",
                "idle_sleep": "standard",
                "rehearsal_mode": "off", "limit_failover": "any", "model_auto_profile": "balanced",
                "model_auto_role_levels": {}, "model_auto_model_levels": {}}.get(key, raw)


def locked_row(session: Session, key: str, empty: Any, by: str = "system") -> AppSetting:
    """The row of `key`, locked until this transaction ends; made with the value `empty` when it is not there yet.

    For every app_settings row that is read and then written back. A row that does not exist cannot be locked, so two
    processes both found nothing and both inserted it: the second one's whole transaction failed (two workers
    starting on an empty database, distill_state, Dec 23)."""
    session.flush()   # read from the database again: nothing of ours may be waiting to be written
    row = session.get(AppSetting, key, with_for_update=True, populate_existing=True)
    if row is None:
        session.execute(insert(AppSetting).values(key=key, value=empty, updated_by=by)
                        .on_conflict_do_nothing(index_elements=["key"]))
        row = session.get(AppSetting, key, with_for_update=True, populate_existing=True)
        assert row is not None
    return row


def get(session: Session, key: str) -> Any:
    return _value(key, session.get(AppSetting, key))


def get_many(session: Session, *keys: str) -> dict[str, Any]:
    """Several settings in one query. One by one, each that was never saved costs a query of its own."""
    rows = {r.key: r for r in session.scalars(select(AppSetting).where(AppSetting.key.in_(keys)))}
    return {key: _value(key, rows.get(key)) for key in keys}


def _value(key: str, row: AppSetting | None) -> Any:
    if row is None:
        return _default(key)
    try:
        return EDITABLE[key].validate(row.value)
    except ValueError:
        return _default(key)


def view(session: Session) -> dict[str, dict[str, Any]]:
    rows = {r.key: r for r in session.scalars(select(AppSetting))}
    out: dict[str, dict[str, Any]] = {}
    for key in EDITABLE:
        row = rows.get(key)
        out[key] = {
            "value": _value(key, row),
            "default": _default(key),
            "source": "saved" if row is not None else "env",
            "updated_at": row.updated_at.isoformat() if row is not None else None,
            "updated_by": row.updated_by if row is not None else None,
        }
    return out


def update(session: Session, changes: dict[str, Any], actor: str) -> dict[str, dict[str, Any]]:
    """Validate everything first, then save. A value of None resets the key to its .env default."""
    unknown = sorted(set(changes) - set(EDITABLE))
    if unknown:
        raise Invalid(f"not editable here: {', '.join(unknown)}", code="not_editable")
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if value is None:
            clean[key] = None
            continue
        try:
            clean[key] = EDITABLE[key].validate(value)
        except ValueError as exc:
            raise Invalid(f"{key}: {exc}", code="invalid_setting") from exc
    for key, value in clean.items():
        before = get(session, key)
        row = session.get(AppSetting, key)
        if value is None:
            if row is not None:
                session.delete(row)
        else:
            row = row or locked_row(session, key, value, actor)
            row.value = value
            row.updated_by = actor
            row.updated_at = func.now()
        audit(session, action="setting.update", target_type="setting", target_id=key, actor_id=actor,
              before={"value": before}, after={"value": value if value is not None else _default(key)})
    session.flush()
    return view(session)
