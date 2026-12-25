"""ADR-215: the platform picks the model for a run ("auto"), to use fewer tokens without losing correctness.

Where a model can be set (the agent, the main developer, a task) the value "auto" hands the choice to the
platform. For each run it picks from the models the agent's own account lists (account_models), by level
(档位 1 cheapest .. 4 strongest):

  1. the level for the run's role, from the owner's profile (saver / balanced / quality) or their own table
  2. the task's own signals: a rework round, a failed earlier run, the owner's feedback on this task
  3. what the results say (if learning is on): the model at that level got too many of these wrong -> one level
     up; a cheaper model has proven itself on this role -> use it; the owner said "too strong" several times ->
     one level down
  4. otherwise, on a small share of first-round runs, try the next cheaper model to find out whether it is
     enough (exploration), so step 3 has something to learn from

Every real run's model is recorded (model_choices) with the reason. From those rows and the platform's own
facts (review verdicts, run outcomes, reported tokens) come the numbers the owner sees:
  correctness (正确率)  per model and role: was the work right the first time
  reflection  (自省)    what the platform concluded from its own picks, and what it changed
  feedback    (回馈)    the owner's "good / too weak / too strong" on a pick; it counts in 1-3 above
Everything above is a setting the owner can change (自由化), and a fixed model anywhere always wins over "auto".

A pick never stops a run: if anything here fails, the run starts with the account's default model.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentInstance, AgentRun, ModelChoice, Review, Task, UsageRecord
from app.services import account_models, agent_models, runtime_settings

AUTO = "auto"
WINDOW_DAYS = 30
STRONG_VOTES = 3   # this many "too strong" (and no "too weak") on a role's model -> one level down
ROLES = ("planner", "developer", "reviewer", "tester", "fixer", "answerer")
PROFILES: dict[str, dict[str, int]] = {
    "saver": {"planner": 2, "developer": 2, "reviewer": 2, "tester": 1, "fixer": 2, "answerer": 1},
    "balanced": {"planner": 3, "developer": 3, "reviewer": 2, "tester": 2, "fixer": 2, "answerer": 2},
    "quality": {"planner": 3, "developer": 3, "reviewer": 3, "tester": 2, "fixer": 3, "answerer": 2},
}
FEEDBACK = ("", "good", "too_weak", "too_strong")


# ------------------------------------------------------------------ settings (validators for runtime_settings)
def profile_value(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in PROFILES:
        raise ValueError("must be saver, balanced or quality")
    return value.strip()


def _json(value: Any) -> Any:
    if isinstance(value, str):
        import json

        try:
            return json.loads(value) if value.strip() else {}
        except ValueError as exc:
            raise ValueError("must be a JSON object") from exc
    return value


def role_levels(value: Any) -> dict[str, int]:
    """{role: 1..4}; a role that is not named follows the profile."""
    value = _json(value)
    if not isinstance(value, dict):
        raise ValueError("must be an object such as {\"reviewer\": 2}")
    out: dict[str, int] = {}
    for role, level in value.items():
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}; roles are {', '.join(ROLES)}")
        if isinstance(level, bool) or not isinstance(level, int) or level not in account_models.LEVELS:
            raise ValueError(f"{role}: level must be 1, 2, 3 or 4")
        out[role] = level
    return out


def model_levels(value: Any) -> dict[str, int]:
    """{"provider:model": 0..4}; 0 = never picked automatically. A model that is not named keeps the guess."""
    import re

    value = _json(value)
    if not isinstance(value, dict) or len(value) > 200:
        raise ValueError("must be an object such as {\"claude_code:haiku\": 1}")
    out: dict[str, int] = {}
    for key, level in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z_]{1,32}:[A-Za-z0-9._:/@\[\]-]{1,100}", key):
            raise ValueError(f"not a provider:model name: {key!r}")
        if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 4:
            raise ValueError(f"{key}: level must be 0 (never automatic) to 4")
        out[key] = level
    return out


def config(session: Session) -> dict[str, Any]:
    have = runtime_settings.get_many(session, *(k for k in runtime_settings.EDITABLE if k.startswith("model_auto_")))
    profile = have["model_auto_profile"]
    own = have["model_auto_role_levels"]
    return {
        "profile": profile, "role_levels_own": own,
        "role_levels": {r: own.get(r, PROFILES[profile][r]) for r in ROLES},
        "model_levels": have["model_auto_model_levels"],
        "threshold": have["model_auto_threshold"],
        "min_samples": have["model_auto_min_samples"],
        "explore_pct": have["model_auto_explore_pct"],
        "learn": have["model_auto_learn"],
        # ADR-216
        "difficulty": have["model_auto_difficulty"], "quota_pct": have["model_auto_quota_pct"],
        "try_new": have["model_auto_try_new"], "weekly_report": have["model_auto_weekly_report"],
    }


# ------------------------------------------------------------------ the facts: was a run's work right
def _provider_models(session: Session, overrides: dict[str, int]) -> dict[str, list[dict[str, Any]]]:
    """Every model any agent of a provider lists (account lists first), for naming and prices."""
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    agents = sorted(session.scalars(select(AgentInstance)),
                    key=lambda a: (not (a.models_json or {}).get("models"), a.id))
    for a in agents:
        if a.provider_id not in agent_models.PROVIDERS:
            continue
        mine = account_models.view(a, overrides)
        if mine["source"] == "builtin" and out[a.provider_id]:
            continue   # another account of this provider was read: its list names the models
        # ADR-263: a model one account may not use shows as usable when another account may
        usable = {m["value"]: m for m in mine["models"] if not m["blocked"]}
        out[a.provider_id] = [usable.get(m["value"], m) if m["blocked"] else m for m in out[a.provider_id]]
        have = {m["value"] for m in out[a.provider_id]}
        out[a.provider_id] += [m for m in mine["models"] if m["value"] not in have]
    return out


def _judge(run: AgentRun, choice: ModelChoice | None, verdict: str | None) -> bool | None:
    """True = right, False = wrong, None = cannot tell (yet). The owner's feedback wins over everything."""
    from app.services.waiting import is_provider_limit, was_model_refused

    if choice is not None and choice.feedback == "too_weak":
        return False
    if choice is not None and choice.feedback in ("good", "too_strong"):
        return True
    if run.status == "failed":
        # a limit, or an account that may not use the model (ADR-263), says nothing about the model
        return None if is_provider_limit(run.error) or was_model_refused(run.error) else False
    if run.status != "succeeded":
        return None
    if run.role in ("developer", "fixer"):
        if verdict is not None:
            return verdict == "pass"   # passed the cross-provider review the first time it was looked at
        if run.tests_passed is False:
            return False
        return None if run.role == "developer" else True
    return True


def _runs(session: Session, since: datetime) -> list[dict[str, Any]]:
    """One dict per real (not Mock) run in the window: its model, verdict, tokens, choice row."""
    runs = list(session.scalars(select(AgentRun).where(
        AgentRun.started_at >= since, AgentRun.adapter.notin_(("mock", ""))).order_by(AgentRun.id)))
    if not runs:
        return []
    ids = [r.id for r in runs]
    choices = {c.run_id: c for c in session.scalars(select(ModelChoice).where(ModelChoice.run_id.in_(ids)))}
    verdicts: dict[int, str] = {}
    for rev in session.scalars(select(Review).where(Review.developer_run_id.in_(ids)).order_by(Review.id)):
        verdicts.setdefault(rev.developer_run_id, rev.verdict)
    usage = {rid: (int(tin or 0), int(tout or 0), float(cost or 0)) for rid, tin, tout, cost in session.execute(
        select(UsageRecord.run_id, func.sum(UsageRecord.input_tokens), func.sum(UsageRecord.output_tokens),
               func.sum(UsageRecord.estimated_cost))
        .where(UsageRecord.run_id.in_(ids), UsageRecord.source_accuracy != "simulated")
        .group_by(UsageRecord.run_id))}
    return [{"run": r, "choice": choices.get(r.id), "right": _judge(r, choices.get(r.id), verdicts.get(r.id)),
             "verdict": verdicts.get(r.id),
             "tokens_in": usage.get(r.id, (0, 0, 0.0))[0], "tokens_out": usage.get(r.id, (0, 0, 0.0))[1],
             "cost": usage.get(r.id, (0, 0, 0.0))[2]} for r in runs]


def _name(models: dict[str, list[dict[str, Any]]], row: dict[str, Any]) -> str:
    run, choice = row["run"], row["choice"]
    asked = choice.model if choice is not None and choice.model else run.model
    return account_models.canonical(models.get(run.provider_id, []), asked) or "(default)"


def metrics(session: Session, days: int = WINDOW_DAYS, now: datetime | None = None,
            rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Per provider, model and role: runs, how many could be judged, how many were right, tokens, feedback."""
    cfg = config(session)
    models = _provider_models(session, cfg["model_levels"])
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows if rows is not None else _runs(session, since):
        run = row["run"]
        key = (run.provider_id, _name(models, row), run.role)
        m = out.setdefault(key, {"provider_id": key[0], "model": key[1], "role": key[2], "runs": 0, "judged": 0,
                                 "right": 0, "tokens": 0, "cost": 0.0, "auto_runs": 0,
                                 "good": 0, "too_weak": 0, "too_strong": 0})
        m["runs"] += 1
        m["tokens"] += row["tokens_in"] + row["tokens_out"]
        m["cost"] += row["cost"]
        if row["right"] is not None:
            m["judged"] += 1
            m["right"] += bool(row["right"])
        choice = row["choice"]
        if choice is not None:
            m["auto_runs"] += bool(choice.auto)
            if choice.feedback:
                m[choice.feedback] += 1
    result = []
    for m in out.values():
        m["rate"] = round(m["right"] / m["judged"], 3) if m["judged"] else None
        m["avg_tokens"] = round(m["tokens"] / m["runs"]) if m["runs"] else 0
        m["cost"] = round(m["cost"], 4)
        m["enough"] = m["judged"] >= cfg["min_samples"]
        result.append(m)
    return sorted(result, key=lambda m: (m["provider_id"], m["role"], m["model"]))


# ------------------------------------------------------------------ the pick
def _by_level(models: list[dict[str, Any]], try_new: bool = False) -> dict[int, dict[str, Any]]:
    """The model used at each level: the first one the account lists there (its newest). With `try_new`
    (ADR-216) a model still on trial, or one that failed its trial, is not used this way."""
    out: dict[int, dict[str, Any]] = {}
    for m in models:
        if try_new and m.get("trial") in ("trying", "failed") and not m.get("level_set"):
            continue
        if m["level"] in account_models.LEVELS:
            out.setdefault(m["level"], m)
    return out


# ------------------------------------------------------------------ ADR-216: difficulty, effort, quota, trials
_HARD = ("重构", "架构", "迁移", "并发", "死锁", "性能", "安全", "加密", "权限", "协议", "状态机", "事务", "兼容",
         "refactor", "architecture", "migrat", "concurren", "deadlock", "race condition", "performance", "security",
         "encrypt", "protocol", "state machine", "transaction", "rewrite", "redesign")
_EASY = ("文案", "错别字", "措辞", "样式", "颜色", "间距", "改名", "重命名", "注释", "文档", "说明", "翻译",
         "typo", "wording", "copy", "style", "color", "colour", "spacing", "rename", "comment", "readme", "docs",
         "translation")
EFFORTS = ("low", "medium", "high", "xhigh")   # "max" is never picked automatically


def difficulty(session: Session, task: Task | None, role: str) -> dict[str, Any]:
    """{"level": easy | normal | hard, "by": ...}: an estimate made before the run starts.
    The owner's own word on the task (metadata difficulty) wins. Work that follows a change (review, test, fix)
    goes by the size of that change; development and planning go by what the task says."""
    if task is None:
        return {"level": "normal", "by": "none"}
    own = str((task.metadata_json or {}).get("difficulty") or "")
    if own in ("easy", "normal", "hard"):
        return {"level": own, "by": "owner"}
    if role in ("reviewer", "tester", "fixer"):
        dev = session.scalars(select(AgentRun).where(
            AgentRun.task_id == task.id, AgentRun.role == "developer", AgentRun.commit_sha != "",
            AgentRun.base_commit_sha != "").order_by(AgentRun.id.desc()).limit(1)).first()
        if dev is not None:
            try:
                from app.services import gitrepo

                rows = [ln.split("\t") for ln in gitrepo.git(
                    gitrepo.repo_path(task.project_id), "diff", "--numstat",
                    f"{dev.base_commit_sha}..{dev.commit_sha}").splitlines() if ln.strip()]
                files = len(rows)
                lines = sum(int(x) for r in rows for x in r[:2] if x.isdigit())
                level = "hard" if files >= 8 or lines >= 400 else "easy" if files <= 2 and lines <= 40 else "normal"
                return {"level": level, "by": "change", "files": files, "lines": lines}
            except Exception:  # noqa: BLE001 - no repository here, a pruned commit: fall back to the text
                pass
    text = f"{task.title}\n{task.description}".lower()
    criteria = len(task.acceptance_criteria or [])
    hard = next((w for w in _HARD if w in text), "")
    easy = next((w for w in _EASY if w in text), "")
    if hard or len(text) > 1500 or criteria >= 6:
        return {"level": "hard", "by": "text", "word": hard, "chars": len(text), "criteria": criteria}
    if easy and len(text) < 400 and criteria <= 2:
        return {"level": "easy", "by": "text", "word": easy, "chars": len(text), "criteria": criteria}
    return {"level": "normal", "by": "text", "chars": len(text), "criteria": criteria}


def pick_effort(supported: list[str], role: str, level: str, cycle: int) -> dict[str, Any]:
    """ADR-216: the thinking effort for a run whose agent says effort = auto. medium by default; easy work and
    light roles one step down; hard work and each rework round one step up; never above xhigh."""
    idx = 1 + {"easy": -1, "hard": 1}.get(level, 0)
    why = [f"difficulty_{level}"] if level != "normal" else []
    if role in ("tester", "answerer"):
        idx -= 1
        why.append("light_role")
    if cycle >= 2:
        idx += 2 if cycle >= 4 else 1
        why.append("rework")
    idx = max(0, min(len(EFFORTS) - 1, idx))
    usable = [e for e in EFFORTS if not supported or e in supported]
    if not usable:
        return {"effort": "", "why": ["unsupported"]}
    at_or_below = [e for e in usable if EFFORTS.index(e) <= idx]
    return {"effort": at_or_below[-1] if at_or_below else usable[0], "why": why}


def quota_used_pct(session: Session, agent: AgentInstance) -> int | None:
    """How much of its 24-hour token cap this agent's account has used (the fuller of its own cap and the
    provider's), or None when no cap is set."""
    from app.services import limits

    shares = []
    own = limits.agent_token_limit(agent.config_json or {})
    if own:
        shares.append(limits.agent_tokens_24h(session, agent.id) / own)
    u = limits.usage_last_24h(session, agent.provider_id)
    if u["token_limit"]:
        shares.append(u["tokens_24h"] / u["token_limit"])
    from app.services import quota

    left = quota.left(session, agent)   # ADR-220: the account's real plan quota counts too
    if left is not None:
        shares.append((100 - left) / 100)
    return round(100 * max(shares)) if shares else None


def settle_trials(session: Session, agent: AgentInstance, cfg: dict[str, Any], stats: list[dict[str, Any]]) -> None:
    """A model on trial that has enough judged runs either passes (it becomes a normal candidate) or fails
    (it is no longer picked; the owner can still give it a level by hand)."""
    stored = agent.models_json or {}
    trial = dict(stored.get("trial") or {})
    changed = False
    for value, info in trial.items():
        if (info or {}).get("state") != "trying":
            continue
        mine = [m for m in stats if m["provider_id"] == agent.provider_id and m["model"] == value]
        judged = sum(m["judged"] for m in mine)
        if judged >= cfg["min_samples"]:
            rate = sum(m["right"] for m in mine) / judged
            trial[value] = {**info, "state": "passed" if rate >= cfg["threshold"] / 100 else "failed",
                            "rate": round(rate, 3), "judged": judged}
            changed = True
    if changed:
        agent.models_json = {**stored, "trial": trial}
        session.flush()


def _nearest(levels: dict[int, dict[str, Any]], want: int) -> int:
    """`want` if a model sits there, else the next stronger, else the next cheaper."""
    for level in sorted(levels):
        if level >= want:
            return level
    return max(levels)


def _lookup(stats: list[dict[str, Any]], provider: str, role: str) -> dict[str, dict[str, Any]]:
    return {m["model"]: m for m in stats if m["provider_id"] == provider and m["role"] == role}


def _learned(cfg: dict[str, Any], levels: dict[int, dict[str, Any]], seen: dict[str, dict[str, Any]],
             level: int, *, may_go_down: bool) -> list[dict[str, Any]]:
    """Step 3: what the results say about `level` for this role. Returns the steps to take (maybe none)."""
    if not cfg["learn"]:
        return []
    threshold = cfg["threshold"] / 100
    steps: list[dict[str, Any]] = []

    def proven(lv: int) -> dict[str, Any] | None:
        m = seen.get(levels[lv]["value"]) if lv in levels else None
        return m if m is not None and m["enough"] else None

    here = proven(level)
    if here is not None and here["rate"] < threshold:
        higher = [lv for lv in levels if lv > level]
        if higher:
            steps.append({"why": "low_rate", "to": min(higher), "model": levels[level]["value"],
                          "rate": here["rate"], "judged": here["judged"]})
        return steps
    if not may_go_down:
        return steps
    while True:
        lower = [lv for lv in levels if lv < level]
        if not lower:
            break
        nxt = max(lower)
        m = proven(nxt)
        if m is None or m["rate"] < threshold:
            break
        steps.append({"why": "proven_cheaper", "to": nxt, "model": levels[nxt]["value"],
                      "rate": m["rate"], "judged": m["judged"]})
        level = nxt
    if not steps:
        cur = seen.get(levels[level]["value"]) if level in levels else None
        lower = [lv for lv in levels if lv < level]
        if cur is not None and lower and cur["too_strong"] >= STRONG_VOTES and not cur["too_weak"]:
            steps.append({"why": "owner_says_strong", "to": max(lower), "model": levels[level]["value"],
                          "votes": cur["too_strong"]})
    return steps


def pick(session: Session, agent: AgentInstance, role: str, task: Task | None, run: AgentRun | None,
         stats: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """{"model", "level", "reason"} for this run, or None when the account lists nothing to pick from."""
    cfg = config(session)
    if stats is None:
        stats = metrics(session)
    if cfg["try_new"]:
        settle_trials(session, agent, cfg, stats)
    listed = account_models.view(agent, cfg["model_levels"])
    levels = _by_level(listed["models"], cfg["try_new"])
    if not levels:
        return None
    base = cfg["role_levels"].get(role, 2)
    level = _nearest(levels, base)
    reason: dict[str, Any] = {"profile": cfg["profile"], "role": role, "base": base, "steps": [],
                              "list": listed["source"]}
    steps: list[dict[str, Any]] = reason["steps"]

    # 2. the task's own signals
    up = 0
    cycle = run.cycle if run is not None else 1
    easy = False
    if cfg["difficulty"]:
        # ADR-216: estimated before the run, so hard work starts on the stronger model instead of failing first
        est = difficulty(session, task, role)
        reason["difficulty"] = est
        if est["level"] == "hard":
            up += 1
            steps.append({"why": "difficulty_hard", **{k: v for k, v in est.items() if k != "level"}})
        easy = est["level"] == "easy"
    if cycle >= 2:
        up += 2 if cycle >= 4 else 1
        steps.append({"why": "rework", "cycle": cycle})
    owner, owner_level = "", 0
    if task is not None:
        earlier = session.scalars(select(AgentRun).where(
            AgentRun.task_id == task.id, AgentRun.role == role, AgentRun.adapter.notin_(("mock", "")),
            AgentRun.id != (run.id if run is not None else 0)).order_by(AgentRun.id.desc()).limit(1)).first()
        from app.services.waiting import is_provider_limit, was_model_refused

        if (earlier is not None and earlier.status == "failed" and up < 2
                and not is_provider_limit(earlier.error) and not was_model_refused(earlier.error)):
            up += 1
            steps.append({"why": "earlier_failed", "run_id": earlier.id})
        said = session.scalars(select(ModelChoice).where(
            ModelChoice.task_id == task.id, ModelChoice.role == role,
            ModelChoice.feedback.in_(("too_weak", "too_strong")))
            .order_by(ModelChoice.feedback_at.desc()).limit(1)).first()
        if said is not None:
            owner, owner_level = said.feedback, said.tier
            steps.append({"why": f"owner_{owner}", "run_id": said.run_id, "level": said.tier})
    for _ in range(up):
        higher = [lv for lv in levels if lv > level]
        if higher:
            level = min(higher)
    if easy and not up and not owner:
        lower_now = [lv for lv in levels if lv < level]
        if lower_now:
            level = max(lower_now)
            steps.append({"why": "difficulty_easy", "to": level,
                          **{k: v for k, v in reason["difficulty"].items() if k != "level"}})
    if owner == "too_weak":      # at least one level above the one the owner called too weak
        level = max(level, _nearest(levels, min(4, owner_level + 1)))
    elif owner == "too_strong":  # at most one level below the one the owner called too strong
        level = min(level, max((lv for lv in levels if lv < owner_level), default=min(levels)))

    # 3. what the results say
    seen = _lookup(stats, agent.provider_id, role)
    for step in _learned(cfg, levels, seen, level, may_go_down=not up and not owner):
        steps.append(step)
        level = step["to"]

    # ADR-216: the account's 24-hour cap is nearly used up -> one level down, so the work goes on for longer
    if cfg["quota_pct"]:
        used = quota_used_pct(session, agent)
        lower_q = [lv for lv in levels if lv < level]
        if used is not None and used >= cfg["quota_pct"] and lower_q:
            level = max(lower_q)
            steps.append({"why": "quota", "to": level, "pct": used})

    # ADR-216: a model new to the account, still on trial, gets a share of the first-round runs at its level
    if cfg["try_new"] and run is not None and cycle == 1 and not up:
        share = max(cfg["explore_pct"], 10)
        for m in listed["models"]:
            if (m.get("trial") == "trying" and m["level"] == level and not m.get("level_set")
                    and (run.id * 2654435761 + 37) % 100 < share):
                steps.append({"why": "trial_new", "model": m["value"]})
                reason["trial"] = True
                return {"model": str(m["value"]), "level": level, "reason": reason}

    # 4. exploration: is the next cheaper model enough? Only when nothing above had an opinion.
    lower = [lv for lv in levels if lv < level]
    if not steps and lower and cfg["explore_pct"] and cfg["learn"] and run is not None:
        cheaper = levels[max(lower)]
        known = seen.get(cheaper["value"])
        if (known is None or not known["enough"]) and (run.id * 2654435761) % 100 < cfg["explore_pct"]:
            steps.append({"why": "explore", "to": max(lower), "model": cheaper["value"]})
            reason["explore"] = True
            level = max(lower)
    return {"model": str(levels[level]["value"]), "level": level, "reason": reason}


def record(session: Session, run: AgentRun, agent: AgentInstance, *, model: str, source: str,
           picked: dict[str, Any] | None, note: str = "", effort: str = "",
           effort_pick: dict[str, Any] | None = None, auto: bool = False) -> None:
    """One row per real run (auto or not), so every model has results to compare."""
    levels = {m["value"]: m["level"] for m in account_models.view(
        agent, runtime_settings.get(session, "model_auto_model_levels"))["models"]}
    reason = dict(picked["reason"]) if picked else {}
    if note:
        reason["note"] = note[:300]
    if effort:
        reason["effort"] = effort
    if effort_pick:
        reason["effort_auto"] = {"why": effort_pick.get("why", []), "difficulty": effort_pick.get("difficulty")}
    row = session.get(ModelChoice, run.id) or ModelChoice(run_id=run.id)
    row.task_id, row.agent_instance_id, row.provider_id, row.role = run.task_id, agent.id, agent.provider_id, run.role
    row.model, row.source, row.auto = model, source, picked is not None or auto
    row.tier = picked["level"] if picked else int(levels.get(model, 0))
    row.reason_json = reason
    session.add(row)


def set_feedback(session: Session, run_id: int, feedback: str, note: str, actor: str) -> ModelChoice:
    from app.services.audit import audit
    from app.services.errors import Invalid, NotFound

    if feedback not in FEEDBACK:
        raise Invalid("feedback must be good, too_weak, too_strong, or empty to take it back", code="invalid")
    row = session.get(ModelChoice, run_id)
    if row is None:
        raise NotFound("no model choice recorded for this run")
    before = row.feedback
    row.feedback, row.feedback_note = feedback, note.strip()[:500]
    row.feedback_by, row.feedback_at = (actor, datetime.now(UTC)) if feedback else ("", None)
    audit(session, action="model.feedback", target_type="run", target_id=str(run_id), actor_id=actor,
          before={"feedback": before}, after={"feedback": feedback, "note": row.feedback_note})
    session.flush()
    return row


# ------------------------------------------------------------------ reflection (自省) and the page
def _saved(models: dict[str, list[dict[str, Any]]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Rough saving of the automatic picks: the same tokens priced at the account's default model against the
    picked model, using the prices the account's list states. None where no price is listed (Codex)."""
    spent = same_at_default = 0.0
    priced = 0
    for row in rows:
        choice = row["choice"]
        if choice is None or not choice.auto or not choice.model:
            continue
        listed = {m["value"]: m for m in models.get(choice.provider_id, [])}
        got = listed.get(choice.model)
        dflt = next((m for m in listed.values() if m["is_default"]), None)
        if got is None or dflt is None or got["price_in"] is None or dflt["price_in"] is None:
            continue
        priced += 1
        spent += (row["tokens_in"] * got["price_in"] + row["tokens_out"] * got["price_out"]) / 1e6
        same_at_default += (row["tokens_in"] * dflt["price_in"] + row["tokens_out"] * dflt["price_out"]) / 1e6
    if not priced:
        return {"runs": 0, "spent_usd": None, "at_default_usd": None, "saved_usd": None, "saved_pct": None}
    return {"runs": priced, "spent_usd": round(spent, 2), "at_default_usd": round(same_at_default, 2),
            "saved_usd": round(same_at_default - spent, 2),
            "saved_pct": round(100 * (same_at_default - spent) / same_at_default) if same_at_default else None}


def reflect(session: Session, cfg: dict[str, Any], stats: list[dict[str, Any]], rows: list[dict[str, Any]],
            models: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """What the platform concluded from its own picks: how they turned out, and for each provider and role
    which model it now uses and why (the same rule `pick` applies, shown in words on the page)."""
    auto = [r for r in rows if r["choice"] is not None and r["choice"].auto]
    judged = [r for r in auto if r["right"] is not None]
    explored = [r for r in auto if (r["choice"].reason_json or {}).get("explore")]
    conclusions = []
    for provider, listed in sorted(models.items()):
        levels = _by_level(listed)
        if not levels:
            continue
        for role in ROLES:
            seen = _lookup(stats, provider, role)
            if not seen:
                continue
            base = _nearest(levels, cfg["role_levels"].get(role, 2))
            steps = _learned(cfg, levels, seen, base, may_go_down=True)
            now_level = steps[-1]["to"] if steps else base
            cur = seen.get(levels[now_level]["value"])
            conclusions.append({
                "provider_id": provider, "role": role, "base_model": levels[base]["value"],
                "model": levels[now_level]["value"],
                "kind": "up" if now_level > base else "down" if now_level < base else (
                    "keep" if seen.get(levels[base]["value"], {}).get("enough") else "learning"),
                "why": steps[-1]["why"] if steps else "",
                "rate": cur["rate"] if cur else None, "judged": cur["judged"] if cur else 0,
            })
    return {
        "auto_runs": len(auto), "judged": len(judged), "right": sum(1 for r in judged if r["right"]),
        "rate": round(sum(1 for r in judged if r["right"]) / len(judged), 3) if judged else None,
        "explored": len(explored),
        "explored_right": sum(1 for r in explored if r["right"]),
        "explored_judged": sum(1 for r in explored if r["right"] is not None),
        "feedback": {k: sum(1 for r in rows if r["choice"] is not None and r["choice"].feedback == k)
                     for k in ("good", "too_weak", "too_strong")},
        "saving": _saved(models, rows),
        "conclusions": conclusions,
    }


def page(session: Session, days: int = WINDOW_DAYS, now: datetime | None = None) -> dict[str, Any]:
    cfg = config(session)
    models = _provider_models(session, cfg["model_levels"])
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    rows = _runs(session, since)
    stats = metrics(session, days, now, rows)
    titles = {t.id: t.title for t in session.scalars(select(Task).where(
        Task.id.in_({r["run"].task_id for r in rows[-60:]} or {0})))}
    recent = []
    for r in reversed(rows[-60:]):
        choice, run = r["choice"], r["run"]
        if choice is None:
            continue
        recent.append({
            "run_id": run.id, "task_id": run.task_id, "task_title": titles.get(run.task_id, ""),
            "agent_id": choice.agent_instance_id, "provider_id": choice.provider_id, "role": choice.role,
            "model": choice.model, "source": choice.source, "auto": choice.auto, "level": choice.tier,
            "reason": choice.reason_json or {}, "effort": str((choice.reason_json or {}).get("effort") or ""),
            "status": run.status, "right": r["right"],
            "tokens": r["tokens_in"] + r["tokens_out"], "feedback": choice.feedback,
            "feedback_note": choice.feedback_note, "at": run.started_at.isoformat(),
        })
    agents = [{"id": a.id, "display_name": a.display_name, "provider_id": a.provider_id, "enabled": a.enabled,
               "auto": str((a.config_json or {}).get("model") or "") == AUTO,
               "effort_auto": str((a.config_json or {}).get("effort") or "") == AUTO,
               "quota_pct": quota_used_pct(session, a)}
              for a in session.scalars(select(AgentInstance).order_by(AgentInstance.id))
              if a.provider_id in agent_models.PROVIDERS]
    return {
        "days": days, "config": cfg, "profiles": PROFILES, "roles": list(ROLES), "agents": agents,
        "models": {p: m for p, m in models.items()}, "metrics": stats,
        "reflection": reflect(session, cfg, stats, rows, models), "recent": recent[:30],
        "weekly": weekly_stored(session),
    }


# ------------------------------------------------------------------ ADR-216: the weekly comparison
WEEKLY_KEY = "model_report_weekly"   # internal row in app_settings; not one of the editable settings


def report(session: Session, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
    """Each model over the last `days`: runs, correctness, rework, tokens, cost, cost per right run, and per
    provider the model that got work right for the least. Cost is what the provider reported, else the
    account's listed price times the tokens, else unknown (then tokens per right run are compared)."""
    cfg = config(session)
    models = _provider_models(session, cfg["model_levels"])
    end = now or datetime.now(UTC)
    since = end - timedelta(days=days)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _runs(session, since):
        run = row["run"]
        if run.started_at > end:
            continue
        key = (run.provider_id, _name(models, row))
        m = out.setdefault(key, {"provider_id": key[0], "model": key[1], "runs": 0, "judged": 0, "right": 0,
                                 "rework": 0, "tokens": 0, "cost": 0.0, "cost_known": True})
        m["runs"] += 1
        m["tokens"] += row["tokens_in"] + row["tokens_out"]
        m["rework"] += row["verdict"] == "changes_requested"
        if row["right"] is not None:
            m["judged"] += 1
            m["right"] += bool(row["right"])
        listed = next((x for x in models.get(key[0], []) if x["value"] == key[1]), None)
        if row["cost"]:
            m["cost"] += row["cost"]
        elif listed is not None and listed["price_in"] is not None:
            m["cost"] += (row["tokens_in"] * listed["price_in"] + row["tokens_out"] * listed["price_out"]) / 1e6
        elif row["tokens_in"] or row["tokens_out"]:
            m["cost_known"] = False
    rows = []
    for m in sorted(out.values(), key=lambda m: (m["provider_id"], m["model"])):
        m["rate"] = round(m["right"] / m["judged"], 3) if m["judged"] else None
        m["cost"] = round(m["cost"], 2) if m["cost_known"] else None
        m["cost_per_right"] = round(m["cost"] / m["right"], 3) if m["cost_known"] and m["right"] else None
        m["tokens_per_right"] = round(m["tokens"] / m["right"]) if m["right"] else None
        rows.append(m)
    best: dict[str, dict[str, Any]] = {}
    for provider in sorted({m["provider_id"] for m in rows}):
        mine = [m for m in rows if m["provider_id"] == provider and m["judged"] >= 3
                and m["rate"] >= cfg["threshold"] / 100]
        by = "cost_per_right" if mine and all(m["cost_per_right"] is not None for m in mine) else "tokens_per_right"
        mine = [m for m in mine if m[by] is not None]
        if mine:
            top = min(mine, key=lambda m: m[by])
            best[provider] = {"model": top["model"], "by": by, "value": top[by], "rate": top["rate"]}
    data = {"days": days, "from": since.isoformat(), "to": end.isoformat(), "rows": rows, "best": best,
            "threshold": cfg["threshold"]}
    data["markdown"] = report_markdown(data)
    return data


def report_markdown(d: dict[str, Any]) -> str:
    day = lambda iso: iso[:10]  # noqa: E731
    lines = [f"# 模型对比（{day(d['from'])} 到 {day(d['to'])}）", ""]
    if not d["rows"]:
        return "\n".join([*lines, "这段时间没有真实运行。"])
    lines += ["| 模型 | 运行 | 正确率 | 返工 | token | 花费 | 每次做对的花费 |", "|---|---|---|---|---|---|---|"]
    for m in d["rows"]:
        rate = "—" if m["rate"] is None else f"{round(m['rate'] * 100)}%（{m['right']}/{m['judged']}）"
        cost = "不知道" if m["cost"] is None else f"${m['cost']:.2f}"
        per = (f"${m['cost_per_right']:.3f}" if m["cost_per_right"] is not None
               else f"{m['tokens_per_right']:,} token" if m["tokens_per_right"] else "—")
        lines.append(f"| {m['model']}（{m['provider_id']}） | {m['runs']} | {rate} | {m['rework']} | "
                     f"{m['tokens']:,} | {cost} | {per} |")
    lines.append("")
    for provider, b in d["best"].items():
        unit = f"${b['value']:.3f}" if b["by"] == "cost_per_right" else f"{b['value']:,} token"
        lines.append(f"- {provider} 最划算的是 **{b['model']}**：正确率 {round(b['rate'] * 100)}%，每次做对 {unit}。")
    if not d["best"]:
        lines.append(f"- 还没有哪个模型有 3 次以上能判断的运行并且正确率达到 {d['threshold']}%，所以先不说谁最划算。")
    lines += ["", "正确 = 开发 / 修复的改动第一次评审就通过，其他工作 = 运行成功；返工 = 评审要求修改的次数。"
              "花费用提供方报的数，没有就按账号标的价格乘 token 估算。"]
    return "\n".join(lines)


def weekly_stored(session: Session) -> dict[str, Any] | None:
    from app.models import AppSetting

    row = session.get(AppSetting, WEEKLY_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else None


def weekly_if_due(session: Session, now: datetime | None = None) -> bool:
    """Called by every worker about once a minute, next to the daily digest. Once per week, from Monday (the
    digest's time zone): compare the last 7 days, keep the report for the page, and push one line if push is
    set up. The advisory lock and the stored week keep several workers from doing it twice."""
    from sqlalchemy import text

    from app.models import AppSetting
    from app.services import digest, notify

    if not runtime_settings.get(session, "model_auto_weekly_report"):
        return False
    moment = now or datetime.now(UTC)
    local = moment.astimezone(digest._zone(session))
    year, week, _ = local.isocalendar()
    tag = f"{year}-W{week:02d}"
    row = session.get(AppSetting, WEEKLY_KEY)
    if row is not None and isinstance(row.value, dict) and row.value.get("week") == tag:
        return False
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(7, 9)")):
        return False
    data = report(session, 7, moment)
    value = {"week": tag, "generated_at": moment.isoformat(), "report": data}
    if row is None:
        session.add(AppSetting(key=WEEKLY_KEY, value=value, updated_by="system"))
    else:
        row.value = value
        row.updated_by = "system"
    session.flush()
    if data["rows"] and notify.enabled(session):
        best = "；".join(f"{p} 最划算 {b['model']}（{round(b['rate'] * 100)}%）" for p, b in data["best"].items())
        body = best or f"{len(data['rows'])} 个模型有运行，还不够下结论"
        try:
            notify.send({"title": "AI Ops Centre：上周模型对比", "body": body, "event": "model_report",
                         "text": f"上周模型对比\n{body}", "content": f"上周模型对比\n{body}",
                         "group": "AI Ops Centre"})
        except Exception:  # noqa: BLE001 - the report is on the page either way
            pass
    return True

