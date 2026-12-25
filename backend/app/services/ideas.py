"""Daily ideas (ADR-149): the incubator's idea pool, the nightly round and founding the best idea.

Every night at ``incubator_ideas_at`` (default 23:00, the digest's time zone) the platform opens a
conversation on the command centre (ADR-138) titled "今日点子": the developer agent proposes 3–5 idea
cards with a score, and the reviewer agent (another provider) scores every card on its own. When both
have answered, the cards go into the pool with the average score. The best cards that score at least
``incubator_min_idea_score`` are marked 待你拍板 (``proposed``, at most ``incubator_daily_new`` a round) and
the owner gets a push. Nothing is founded and no development token is spent until the owner approves a
card (the owner, 6 Dec: "我没拍板之前也先不动"). The owner's own ideas (POST /incubator/ideas) go into the same
pool with a bonus. Ideas are of two kinds: ``platform`` (make the agent platform better) and ``work``
(make the owner's daily work better); the round is briefed with the owner's own recent words on the command
centre and his work brief (``incubator_brief``) so it knows his workflow.

The pool is one internal row in app_settings (no migration; capped at POOL_KEEP ideas).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AppSetting, Conversation, ConversationMessage, Project, Task
from app.services import incubator, runtime_settings
from app.services.audit import audit
from app.services.errors import Conflict, DomainError, Invalid, NotFound

POOL_KEY = "incubator_ideas"           # internal rows, not editable settings
LAST_ROUND_KEY = "incubator_last_round"
BRIEF_KEY = "incubator_brief"          # the owner's own words about his work, for the rounds
CATEGORIES = ("platform", "work")
POOL_KEEP = 200
SINK_DAYS = 30
OWNER_BONUS = 10
ROUND_MARK = "incubator_round"         # Conversation title prefix that marks a nightly round
TITLE = "🌱 今日点子"
FIELDS = ("title", "problem", "who", "mvp", "platform_fit", "acceptance", "category")

PROMPT = """{title}（{day}）

这是 AI 运营中心每晚的“点子孵化”。请提出 3 到 5 个可以在一周内做出最小可用版本的小项目点子，
两类都要有：platform（让这个 Agent 平台更好、更高效）和 work（优化主人的日常工作流程）。
这一步只是出点子，主人会参与讨论并拍板，没拍板的点子不会开工。

优先从这些来源找（按优先级）：
1. 主人 自己写进点子池、还没立项的点子：
{owner}
2. 主人 介绍自己工作的话（工作背景）：
{brief}
3. 主人 最近在指挥中心下的指令和问题（从中看他的工作流程和痛点）：
{orders}
4. 平台自己的痛点（最近失败或卡住的任务、反复出现的问题）：
{pain}
5. 已经在孵化的项目，以及它们留下的“以后再说”（不要重复已有的项目）：
{incubating}

每个点子写清：类别（platform 或 work）、标题、要解决的问题、给谁用、
一周内的最小版本、和平台的关系（能不能以后合并进主平台）、3 条左右验收标准。
约束：零第三方依赖优先，本机运行，不碰隐私数据，不需要新的账号、密钥或付费服务。

打分（0–100）：对主人的价值 30、一周内能做出 MVP 20、毕业潜力 20、成本 15、风险与隐私 15。

开发 Agent：在回答最后附上一个 ```json 代码块，格式：
{{"ideas": [{{"category": "platform", "title": "...", "problem": "...", "who": "...", "mvp": "...",
  "platform_fit": "...", "acceptance": ["...", "..."], "score": 0}}]}}

审核 Agent：独立给开发 Agent 的每个点子打分（不要照抄它的分），指出最大的风险，在最后附上 ```json 代码块：
{{"scores": [{{"n": 1, "score": 0, "risk": "..."}}]}}（n 是点子的序号，从 1 开始）
"""


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- pool


def _row(session: Session, key: str) -> AppSetting | None:
    return session.get(AppSetting, key)


def pool(session: Session) -> list[dict[str, Any]]:
    row = _row(session, POOL_KEY)
    value = row.value if row is not None else None
    ideas = value.get("ideas") if isinstance(value, dict) else None
    return [i for i in ideas if isinstance(i, dict)] if isinstance(ideas, list) else []


def _save_pool(session: Session, ideas: list[dict[str, Any]]) -> None:
    # Keep founded ones and the newest others when trimming.
    if len(ideas) > POOL_KEEP:
        keep = {i["id"] for i in ideas if i.get("status") == "founded"}
        rest = [i for i in ideas if i["id"] not in keep]
        drop = {i["id"] for i in rest[: len(ideas) - POOL_KEEP]}
        ideas = [i for i in ideas if i["id"] not in drop]
    row = _row(session, POOL_KEY)
    value = {"ideas": ideas, "next_id": _next_id(session, ideas)}
    if row is None:
        session.add(AppSetting(key=POOL_KEY, value=value, updated_by="system"))
    else:
        row.value = value
    session.flush()


def _next_id(session: Session, ideas: list[dict[str, Any]]) -> int:
    row = _row(session, POOL_KEY)
    stored = row.value.get("next_id", 1) if row is not None and isinstance(row.value, dict) else 1
    return max([int(stored)] + [int(i.get("id", 0)) + 1 for i in ideas])


def _clean(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in FIELDS:
        value = raw.get(key)
        if key == "acceptance":
            items = value if isinstance(value, list) else [value] if value else []
            out[key] = [str(x)[:500] for x in items if str(x).strip()][:8]
        elif key == "category":
            out[key] = value if value in CATEGORIES else "platform"
        elif value is not None:
            out[key] = str(value).strip()[:2000]
    return out


def add(session: Session, ideas: list[dict[str, Any]], *, source: str, round_id: int | None = None,
        actor: str = "platform") -> list[dict[str, Any]]:
    """Put ideas into the pool; each needs a title. Returns the stored ones."""
    current = pool(session)
    next_id = _next_id(session, current)
    stored = []
    now = _now().isoformat()
    for raw in ideas:
        card = _clean(raw)
        if not card.get("title"):
            continue
        scores = {k: int(v) for k, v in (raw.get("scores") or {}).items()
                  if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100}
        idea = {"id": next_id, **card, "source": source, "status": "pool", "created_at": now, "scores": scores,
                "score": _average(scores, source), "round": round_id, "project_id": None,
                "notes": [str(n)[:500] for n in raw.get("notes", []) if n][:4]}
        next_id += 1
        current.append(idea)
        stored.append(idea)
    _save_pool(session, current)
    if stored:
        audit(session, action="incubation.ideas", target_type="ideas", target_id=round_id or 0, actor_id=actor,
              after={"ids": [i["id"] for i in stored], "source": source})
    return stored


def _average(scores: dict[str, int], source: str) -> int | None:
    if not scores:
        return None
    avg = round(sum(scores.values()) / len(scores))
    return min(100, avg + OWNER_BONUS) if source == "owner" else avg


def add_owner_idea(session: Session, card: dict[str, Any], actor: str) -> dict[str, Any]:
    stored = add(session, [card], source="owner", actor=actor)
    if not stored:
        raise Invalid("an idea needs a title", code="invalid_idea")
    return stored[0]


def set_status(session: Session, idea_id: int, status: str, actor: str) -> dict[str, Any]:
    if status not in ("pool", "dropped", "proposed"):
        raise Invalid("status must be pool, proposed or dropped", code="invalid_status")
    ideas = pool(session)
    idea = next((i for i in ideas if i["id"] == idea_id), None)
    if idea is None:
        raise NotFound("idea not found")
    if idea.get("status") == "founded":
        raise Conflict("这个点子已经立项 (already founded)", code="idea_founded")
    idea["status"] = status
    _save_pool(session, ideas)
    audit(session, action="incubation.idea_status", target_type="idea", target_id=idea_id, actor_id=actor,
          after={"status": status})
    return idea


# --------------------------------------------------------------------------- parsing the agents' answers


def _json_blocks(text_: str) -> list[Any]:
    out = []
    for block in re.findall(r"```(?:json)?\s*(.*?)```", text_ or "", flags=re.S):
        try:
            out.append(json.loads(block))
        except ValueError:
            continue
    if not out:
        start, end = (text_ or "").find("{"), (text_ or "").rfind("}")
        if 0 <= start < end:
            try:
                out.append(json.loads(text_[start:end + 1]))
            except ValueError:
                pass
    return out


def parse_ideas(text_: str) -> list[dict[str, Any]]:
    for data in reversed(_json_blocks(text_)):
        ideas = data.get("ideas") if isinstance(data, dict) else data if isinstance(data, list) else None
        if isinstance(ideas, list):
            return [i for i in ideas if isinstance(i, dict) and i.get("title")][:5]
    return []


def parse_scores(text_: str) -> dict[int, dict[str, Any]]:
    for data in reversed(_json_blocks(text_)):
        scores = data.get("scores") if isinstance(data, dict) else None
        if isinstance(scores, list):
            out: dict[int, dict[str, Any]] = {}
            for s in scores:
                if isinstance(s, dict) and isinstance(s.get("n"), int) and isinstance(s.get("score"), int | float):
                    out[int(s["n"])] = {"score": max(0, min(100, int(s["score"]))), "risk": str(s.get("risk", ""))}
            return out
    return {}


# --------------------------------------------------------------------------- the nightly round


def _bullets(lines: list[str]) -> str:
    return "\n".join(f"   - {ln}" for ln in lines) if lines else "   - （暂无）"


def round_prompt(session: Session, day: str) -> str:
    owner = [f"{i['title']}：{i.get('problem', '')[:200]}" for i in pool(session)
             if i.get("source") == "owner" and i.get("status") == "pool"][:10]
    since = _now() - timedelta(days=7)
    bad = session.scalars(select(Task).where(Task.state.in_(("failed", "blocked")), Task.updated_at >= since)
                          .order_by(Task.updated_at.desc()).limit(8))
    pain = [f"#{t.id} {t.title}（{t.state}）：{(t.state_reason or '')[:160]}" for t in bad]
    incubating = []
    for p in session.scalars(select(Project).order_by(Project.id)):
        data = incubator.record(p)
        if data:
            problem = (data.get("idea") or {}).get("problem", p.description)
            incubating.append(f"{p.name}（{data['stage']}）：{problem[:160]}")
    brief_row = _row(session, BRIEF_KEY)
    brief = [ln.strip() for ln in str(brief_row.value if brief_row is not None else "").splitlines() if ln.strip()]
    return PROMPT.format(title=TITLE, day=day, owner=_bullets(owner), brief=_bullets(brief[:40]),
                         orders=_bullets(recent_orders(session)), pain=_bullets(pain),
                         incubating=_bullets(incubating))


def recent_orders(session: Session, days: int = 14, limit: int = 20) -> list[str]:
    """The owner's own recent words on the command centre (ADR-138), not the rounds' prompts."""
    since = _now() - timedelta(days=days)
    rows = session.execute(
        select(ConversationMessage.text).join(Conversation, Conversation.id == ConversationMessage.conversation_id)
        .where(ConversationMessage.author == "owner", ConversationMessage.created_at >= since,
               Conversation.kind != ROUND_MARK)
        .order_by(ConversationMessage.id.desc()).limit(limit)).all()
    return [" ".join(str(r[0]).split())[:200] for r in rows if str(r[0]).strip()]


def get_brief(session: Session) -> str:
    row = _row(session, BRIEF_KEY)
    return str(row.value) if row is not None and row.value else ""


def set_brief(session: Session, value: str, actor: str) -> str:
    value = value.strip()[:8000]
    row = runtime_settings.locked_row(session, BRIEF_KEY, "", actor)
    row.value = value
    row.updated_by = actor
    session.flush()
    audit(session, action="incubation.brief", target_type="ideas", target_id=0, actor_id=actor,
          after={"chars": len(value)})
    return value


def enabled(session: Session) -> bool:
    """ADR-176: the incubator's master switch (default off, so nothing spends model usage by itself)."""
    return bool(runtime_settings.get(session, "incubator_enabled"))


def start_round(session: Session, *, actor: str = "platform", now: datetime | None = None) -> Conversation:
    """Open tonight's idea conversation (the agents answer it like any order on the command centre).

    ADR-177: the switch (ADR-176) governs only what runs by itself; a round the owner asks for runs anyway."""
    from app.services import conversations as conv_svc

    day = (now or _now()).astimezone(_zone(session)).date().isoformat()
    conv = conv_svc.create(session, project_id=None, text=round_prompt(session, day), review=True)
    conv.title = f"{TITLE} {day}"
    conv.kind = ROUND_MARK
    session.flush()
    audit(session, action="incubation.round", target_type="conversation", target_id=conv.id, actor_id=actor)
    return conv


def _zone(session: Session) -> Any:
    from app.services.digest import _zone as digest_zone

    return digest_zone(session)


def round_if_due(session: Session, now: datetime | None = None) -> Conversation | None:
    """Called about once a minute: start tonight's round once the configured time has passed."""
    at = runtime_settings.get(session, "incubator_ideas_at")
    if not at:
        return None
    hh, mm = (int(x) for x in str(at).split(":"))
    local = (now or _now()).astimezone(_zone(session))
    if (local.hour, local.minute) < (hh, mm):
        return None
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(7, 8)")):
        return None
    today = local.date().isoformat()
    row = _row(session, LAST_ROUND_KEY)
    if row is not None and row.value == today:
        return None
    conv = start_round(session, now=now)
    if row is None:
        session.add(AppSetting(key=LAST_ROUND_KEY, value=today, updated_by="system"))
    else:
        row.value = today
    session.flush()
    return conv


def collect_rounds(session: Session) -> tuple[int, list[int]]:
    """Rounds whose agents have both answered: their ideas go into the pool (once).
    Returns (rounds collected, idea ids added)."""
    added: list[int] = []
    rounds = 0
    for conv in session.scalars(select(Conversation).where(Conversation.kind == ROUND_MARK)
                                .order_by(Conversation.id)):
        msgs = list(session.scalars(select(ConversationMessage).where(ConversationMessage.conversation_id == conv.id)
                                    .order_by(ConversationMessage.id)))
        agents = [m for m in msgs if m.author == "agent"]
        if not agents or any(m.status in ("pending", "running") for m in agents):
            continue
        if any((m.data or {}).get("collected") for m in msgs if m.author == "owner"):
            continue
        dev = next((m for m in agents if m.role == "developer" and m.status == "done"), None)
        rev = next((m for m in agents if m.role == "reviewer" and m.status == "done"), None)
        cards = parse_ideas(dev.text) if dev else []
        scores = parse_scores(rev.text) if rev else {}
        for n, card in enumerate(cards, start=1):
            card_scores: dict[str, int] = {}
            own = card.get("score")
            if dev and isinstance(own, int | float) and not isinstance(own, bool):
                card_scores[f"{dev.agent_id}"] = max(0, min(100, int(own)))
            if rev and n in scores:
                card_scores[f"{rev.agent_id}"] = scores[n]["score"]
            card["scores"] = card_scores
            notes = []
            if len(card_scores) == 2 and abs(list(card_scores.values())[0] - list(card_scores.values())[1]) > 20:
                notes.append("两家打分相差超过 20 分")
            if rev and n in scores and scores[n]["risk"]:
                notes.append("风险：" + scores[n]["risk"])
            card["notes"] = notes
        stored = add(session, cards, source="agents", round_id=conv.id)
        rounds += 1
        added += [i["id"] for i in stored]
        owner = next(m for m in msgs if m.author == "owner")
        owner.data = {**(owner.data or {}), "collected": True, "idea_ids": [i["id"] for i in stored]}
        from app.services.conversations import _say

        _say(session, conv, (f"已把 {len(stored)} 个点子放进点子池（孵化页可以看到打分）。" if stored else
                             "没有从回答里读出点子（缺少 JSON 代码块），这一轮作废，明晚再来。"),
             data={"idea_ids": [i["id"] for i in stored]})
    return rounds, added


# --------------------------------------------------------------------------- founding


def handoff(idea: dict[str, Any]) -> str:
    acc = ("\n".join(f"{n}. {a}" for n, a in enumerate(idea.get("acceptance") or [], start=1))
           or "1. 能在本机启动并完成主要流程")
    return (f"# {idea['title']}\n\n"
            f"由 AI 运营中心的“每日点子孵化”生成（点子 #{idea['id']}，评分 {idea.get('score')}）。\n\n"
            f"## 要解决的问题\n\n{idea.get('problem', '')}\n\n## 给谁用\n\n{idea.get('who', '主人')}\n\n"
            f"## 一周内的最小版本\n\n{idea.get('mvp', '')}\n\n## 和平台的关系\n\n{idea.get('platform_fit', '')}\n\n"
            f"## 验收标准\n\n{acc}\n\n## 工程约束\n\n- 零第三方依赖优先，本机运行，自带测试命令和 README。\n"
            "- 不碰隐私数据，不需要新的账号、密钥或付费服务；示例数据都是虚构的。\n"
            "- 先交付能跑的最小版本，再小步修改。\n")


def found(session: Session, idea_id: int, *, actor: str, start: bool = True,
          now: datetime | None = None, conversation_id: int | None = None) -> dict[str, Any]:
    """The owner approved the idea (拍板): make it a project at 立项 with its handoff as the brief, and a goal
    for the planner. Only a person calls this; the platform never founds on its own."""
    if actor == "platform" or actor.startswith("agent"):
        raise Conflict("立项要你本人拍板 (only a person can found an idea)", code="idea_needs_owner")
    from app.services import tasks as task_svc

    ideas = pool(session)
    idea = next((i for i in ideas if i["id"] == idea_id), None)
    if idea is None:
        raise NotFound("idea not found")
    if idea.get("status") == "founded":
        raise Conflict("这个点子已经立项 (already founded)", code="idea_founded")
    cap = int(runtime_settings.get(session, "incubator_max_active"))
    active = incubator.overview(session)["active"]
    if cap and active >= cap:
        raise Conflict(f"同时在孵的项目已到上限 {cap} 个 (incubator_max_active)", code="incubator_full")
    taken = set(session.scalars(select(Project.name)))
    base = str(idea["title"])[:180]
    name = next(n for n in (base if i == 1 else f"{base} ({i})" for i in range(1, 1000)) if n not in taken)
    brief = handoff(idea)
    settings: dict[str, Any] = {}
    try:   # with quick start on (ADR-126) the project gets its folder and handoff.md like a quick start
        from app.services import localcopy

        folder_ref = localcopy.make_quick_folder(name)
        folder = localcopy.resolve(folder_ref)
        if folder is not None:
            (folder / "handoff.md").write_text(brief, encoding="utf-8")
            settings["local_folder"] = folder_ref
    except Exception:  # noqa: BLE001 - no quick-start folder: the brief lives in the goal instead
        pass
    from app.services import proof

    if proof.initial(session):
        settings["proof"] = proof.initial(session)   # ADR-154
    project = Project(name=name, description=str(idea.get("problem", ""))[:2000], settings_json=settings)
    session.add(project)
    session.flush()
    audit(session, action="project.from_idea", target_type="project", target_id=project.id, actor_id=actor,
          after={"idea": idea_id, "name": name})
    incubator.enroll(session, project.id, stage="founded", reason=f"点子 #{idea_id} 立项（{idea.get('score')} 分）",
                     idea={"problem": idea.get("problem"), "who": idea.get("who"), "mvp": idea.get("mvp"),
                           "platform_fit": idea.get("platform_fit"), "source": f"idea #{idea_id}"}, actor=actor)
    goal = task_svc.create_task(session, {
        "project_id": project.id, "title": f"按点子开工：{name}"[:300],
        "description": ("Break this incubated idea into development tasks for its first, minimal version. The brief "
                        "below is the complete requirement; where it leaves a detail open, choose sensibly and say "
                        "so in the task.\n\n" + brief),
        "acceptance_criteria": idea.get("acceptance") or ["The minimal version runs locally and passes its tests"],
        "metadata_json": {"kind": "goal", "incubator_idea": idea_id,
                          # ADR-194: founded from a 今日点子 follow-up: its progress shows in that conversation
                          **({"conversation_id": conversation_id} if conversation_id else {})},
    })
    goal_id = task_svc.start_task(session, goal.id).id if start else goal.id
    when = (now or _now()).isoformat()
    for i in ideas:
        if i["id"] == idea_id:
            i.update(status="founded", project_id=project.id, founded_at=when)
    _save_pool(session, ideas)
    return {"idea_id": idea_id, "project_id": project.id, "goal_task_id": goal_id}


# --------------------------------------------------------------------------- 追问里拍板 (ADR-194)

_YES = re.compile(r"同意|批准|立项|开干|开工|直接做|就做|做吧|干吧|可以做|可以，|"
                  r"^\s*可以\s*$|^\s*好的?\s*$|行，|没问题|"
                  r"\b(approve|approved|go ahead|do it|found it)\b", re.I)
_NO = re.compile(r"不同意|不批准|不要|别做|先不|暂不|不用|不立项|等等再|再想想|\b(don'?t|not yet|no)\b", re.I)
_NUM = re.compile(r"(?:#|点子\s*#?)(\d+)|第\s*(\d+)\s*[个条号]|(\d+)\s*[号个条]|(?<![\d#.])(\d{1,2})(?![\d.%])")


def consent(text_: str) -> bool:
    """The owner's follow-up clearly says yes (同意 / 直接做 / 立项 …) and not no."""
    return bool(_YES.search(text_)) and not _NO.search(text_)


def _picked(text_: str, round_ids: list[int], ideas: list[dict[str, Any]]) -> tuple[list[int], str]:
    """Which ideas a yes means: numbers in the text (1..N = the round's own order, #id / 点子 12 = pool id),
    else the round's ideas waiting for the owner (待你拍板). Returns (idea ids, why none)."""
    by_id = {int(i["id"]): i for i in ideas}
    chosen: list[int] = []
    for m in _NUM.finditer(text_):
        pool_ref = m.group(1)
        n = int(next(g for g in m.groups() if g))
        if pool_ref and n in by_id:
            chosen.append(n)
        elif 1 <= n <= len(round_ids):
            chosen.append(round_ids[n - 1])
        elif n in by_id:
            chosen.append(n)
    if not chosen:
        chosen = [i for i in round_ids if by_id.get(i, {}).get("status") == "proposed"]
        if not chosen and len(round_ids) == 1:
            chosen = list(round_ids)
    seen: list[int] = []
    for i in chosen:
        if i not in seen:
            seen.append(i)
    if not seen:
        return [], ("这一轮有好几个点子，没有一个标成“待你拍板”，不知道你同意的是哪个。"
                    "请写编号再追问一次，例如“同意 2 号，直接做”。")
    return seen, ""


def found_from_follow_up(session: Session, conv: Conversation, text_: str, *, actor: str) -> bool:
    """ADR-194: the owner answered a 今日点子 round with a clear yes. Found the idea(s) exactly like 点子池 →
    批准立项 (same caps and rules; only a person), and say in the conversation what was founded and where to
    look. Returns True when it was a yes (handled here; no agent reply is queued, which would cost tokens)."""
    if conv.kind != ROUND_MARK or not consent(text_):
        return False
    from app.services.conversations import _say

    ideas = pool(session)
    round_ids = [int(i["id"]) for i in ideas if i.get("round") == conv.id]
    if not round_ids:
        _say(session, conv, "这一轮的点子还没放进点子池（Agent 还在回答，或者回答里没读出点子），现在没法立项。"
             "等这一轮出现“已把 N 个点子放进点子池”后再说一次“同意”。", kind="error")
        return True
    chosen, why = _picked(text_, round_ids, ideas)
    if not chosen:
        done = [i for i in ideas if int(i["id"]) in round_ids and i.get("status") == "founded"]
        if done:
            why = ("这一轮" + "、".join(f"点子 #{i['id']}「{i.get('title', '')}」" for i in done)
                   + " 之前已经立项了，在“孵化”页能看到。还想立项这一轮别的点子，请写编号，例如“同意 2 号”。")
        _say(session, conv, why, kind="error")
        return True
    by_id = {int(i["id"]): i for i in ideas}
    lines: list[str] = []
    founded: list[dict[str, Any]] = []
    for idea_id in chosen:
        idea = by_id.get(idea_id, {})
        title = idea.get("title", f"#{idea_id}")
        try:
            with session.begin_nested():
                out = found(session, idea_id, actor=actor, conversation_id=conv.id)
        except DomainError as exc:
            lines.append(f"- 点子 #{idea_id}「{title}」没有立项：{_why_zh(str(exc))}")
            continue
        project = session.get(Project, out["project_id"])
        founded.append(out)
        lines.append(f"- 点子 #{idea_id}「{title}」已立项：项目「{project.name if project else out['project_id']}」"
                     f"（#{out['project_id']}），规划任务 #{out['goal_task_id']} 已开始拆任务。")
    head = (f"已按你的同意立项 {len(founded)} 个（和点子池里点“批准立项”一样）：" if founded
            else "这次没有立项：")
    tail = ("\n\n在“孵化”页的“孵化项目”和“项目”页都能看到；拆出的任务和进度会接着写在这个对话里。"
            if founded else "")
    _say(session, conv, head + "\n" + "\n".join(lines) + tail, kind="progress" if founded else "error",
         data={"founded": founded})
    return True


def _why_zh(msg: str) -> str:
    if "上限" in msg or "incubator_max_active" in msg:
        return (msg.split(" (")[0] + "。先在“孵化”页把一个项目冻结或归档，或在设置里调高 incubator_max_active，"
                "再说一次“同意”")
    if "已经立项" in msg or "already founded" in msg:
        return "它之前已经立项了"
    return msg


def propose_best(session: Session, now: datetime | None = None) -> list[int]:
    """Mark the round's best ideas 待你拍板 (status proposed) and tell the owner. Nothing is founded:
    only the owner's approval (found) starts work and spends development tokens."""
    n = int(runtime_settings.get(session, "incubator_daily_new"))
    bar = int(runtime_settings.get(session, "incubator_min_idea_score"))
    ideas = pool(session)
    fresh = sorted((i for i in ideas if i.get("status") == "pool" and isinstance(i.get("score"), int)
                    and i["score"] >= bar), key=lambda i: (-i["score"], int(i["id"])))[:n]
    if not fresh:
        return []
    when = (now or _now()).isoformat()
    picked = {i["id"] for i in fresh}
    for i in ideas:
        if i["id"] in picked:
            i.update(status="proposed", proposed_at=when)
    _save_pool(session, ideas)
    _notify_proposed(session, [i for i in ideas if i["id"] in picked])
    return sorted(picked)


def _notify_proposed(session: Session, picked: list[dict[str, Any]]) -> None:
    from app.config import get_settings
    from app.services import notify

    if not picked or not notify.enabled(session):
        return
    base = get_settings().notify_base_url.rstrip("/")
    head = f"今日点子：{len(picked)} 个等你拍板"
    body = "\n".join(f"{i.get('score')} 分 · {i['title']}" for i in picked)
    url = f"{base}/incubator"
    msg = {"title": head, "body": body, "url": url, "event": "incubator.proposed",
           "text": f"{head}\n{body}\n{url}", "content": f"{head}\n{body}\n{url}", "group": "AI Ops Centre"}
    session.info.setdefault("aiops_notify", []).append(msg)


def sink_old(session: Session, now: datetime | None = None) -> list[int]:
    """Ideas nobody picked for SINK_DAYS sink to the bottom of the pool."""
    now = now or _now()
    ideas = pool(session)
    sunk = []
    for i in ideas:
        try:
            created = datetime.fromisoformat(str(i.get("created_at")))
        except ValueError:
            continue
        if i.get("status") in ("pool", "proposed") and now - created >= timedelta(days=SINK_DAYS):
            i["status"] = "sunk"
            sunk.append(int(i["id"]))
    if sunk:
        _save_pool(session, ideas)
    return sunk


def tick(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """The worker's once-a-minute step for ideas: start tonight's round, collect answers, found the best."""
    out: dict[str, Any] = {}
    # ADR-176: switched off, no new round starts (a round is a model conversation). Answers of a round
    # already running are still collected below, which costs nothing.
    conv = round_if_due(session, now) if enabled(session) else None
    if conv is not None:
        out["round"] = conv.id
    rounds, added = collect_rounds(session)
    if added:
        out["ideas"] = added
    proposed = propose_best(session, now) if rounds else []   # right after a round, not every minute
    if proposed:
        out["proposed"] = proposed
    sunk = sink_old(session, now)
    if sunk:
        out["sunk"] = sunk
    return out
