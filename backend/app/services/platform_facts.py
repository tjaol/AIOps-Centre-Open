"""Everything else the answering agent may need about the platform, picked by what the owner asks (ADR-205).

ADR-139 gave the answer area the agents, the task states and the tasks the owner names. The owner then asked
"how is the AI Ops Centre project using the two machines?" and the answer could not know: machines,
terminals, machine profiles, task machine runs, bookings, GPU warnings, projects, CI, budgets, lessons,
ideas, approvals and settings were all invisible to it.

Two layers keep the prompt small:
  * an overview, always: one line per subject (what exists, how many, what is wrong), so the agent knows what
    it could be asked and never has to guess that something does not exist;
  * the detail of the subjects the owner's words touch (keywords, machine names, project names), each block
    capped. Each fact carries where it comes from (task #, machine, terminal #, time) so the answer can cite it.

Times are written in the owner's time zone (digest_timezone). Built from the database; data, never instructions.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    AgentInstance,
    Approval,
    AppSetting,
    Conversation,
    ConversationMessage,
    Lesson,
    Machine,
    MachineBooking,
    MachineShare,
    Project,
    Task,
    TaskEvent,
    TaskRetro,
    TerminalChunk,
    TerminalSession,
    UsageRecord,
)

log = logging.getLogger(__name__)

BLOCK_CHARS = 7000          # one subject's detail at most
DETAIL_CHARS = 24000        # all detail blocks together
SESSIONS_PER_MACHINE = 6
COMMANDS_PER_SESSION = 8
LIVE_FRESH = timedelta(minutes=5)   # a machine's live reading (written every minute by the api) counts this long

# subject: words in the owner's question that ask about it (Chinese and English)
TOPICS: dict[str, str] = {
    "machines": r"机器|算力|终端|terminal|machine|3090|gpu|显卡|显存|\bmac\b|苹果|服务器|server|预约|时刻表|booking"
                r"|nvidia|ssh|档案|tmux|训练|跑在|跑了|资源|小代理",
    "projects": r"项目|project|仓库|repo|分支|branch|目标|进度|进展|kickoff|handoff",
    "usage": r"预算|成本|花了|花费|token|费用|cost|budget|用量|额度|多少钱|美元|开销",
    "ci": r"\bci\b|本机\s*ci|测试|合并|merge|\bpr\b|pull request|提交|commit|交付|绿|红",
    "learning": r"经验|复盘|教训|lesson|retro|成效|评分|得分|一次通过|返工",
    "incubator": r"点子|孵化|idea|incubat|毕业|月度|生命周期|试用|立项",
    "approvals": r"审批|approval|批准|待批|待审|拍板",
    "attention": r"失败|卡住|卡在|停下|停了|阻塞|blocked|failed|为什么|原因|注意|提醒|报错|错误|error|异常|挂了",
    "agents": r"模型|model|思考|effort|agent|智能体|claude|codex|主力|opus|sonnet",
    "brainstorm": r"头脑风暴|讨论|brainstorm|正反方",
    "upgrade": r"升级|重建|rebuild|upgrade|版本|部署|自动更新",
    "orders": r"指令|之前问|上次|对话|聊过|问过|order|下达",
    "phone": r"推送|通知|push|手机|notify|webhook|安静时段",
}
_TOPIC_RE = {k: re.compile(v, re.IGNORECASE) for k, v in TOPICS.items()}
TOPIC_ZH = {"machines": "算力", "projects": "项目", "usage": "用量与成本", "ci": "本机 CI 与交付",
            "learning": "复盘与经验", "incubator": "点子与孵化", "approvals": "审批", "attention": "需要注意",
            "agents": "Agent 设置", "brainstorm": "头脑风暴", "upgrade": "升级", "orders": "以前的指令",
            "phone": "手机推送"}


# --------------------------------------------------------------------------- helpers


def _tz() -> Any:
    from app.services.bookings import _tz as tz

    return tz()


def when(at: datetime | str | float | None, *, day: bool = True) -> str:
    """A time in the owner's zone: "12-13 20:15". Machine-run records (ADR-204) store epoch seconds."""
    if at is None or at == "":
        return "-"
    if isinstance(at, bool):
        return str(at)
    if isinstance(at, int | float):
        try:
            at = datetime.fromtimestamp(float(at), UTC)
        except (OverflowError, OSError, ValueError):
            return str(at)
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return str(at)[:16]
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(_tz()).strftime("%m-%d %H:%M" if day else "%H:%M")


def cut(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _now() -> datetime:
    return datetime.now(UTC)


def topics_for(db: Session, text: str) -> list[str]:
    """The subjects the owner's words touch, in TOPICS order. A machine's or a project's name counts too."""
    text = text or ""
    found = [k for k, rx in _TOPIC_RE.items() if rx.search(text)]
    low = text.lower()
    if "machines" not in found:
        names = [n for n in db.scalars(select(Machine.name)) if n]
        if any(n.lower() in low for n in names):
            found.append("machines")
    if "projects" not in found:
        names = [n for n in db.scalars(select(Project.name)) if n and len(n) >= 2]
        if any(n.lower() in low for n in names):
            found.append("projects")
    return [k for k in TOPICS if k in found]


def mentioned_projects(db: Session, text: str) -> list[Project]:
    low = (text or "").lower()
    return [p for p in db.scalars(select(Project).order_by(Project.id)) if p.name and p.name.lower() in low]


def _capped(lines: list[str], limit: int = BLOCK_CHARS) -> list[str]:
    out: list[str] = []
    size = 0
    for line in lines:
        size += len(line) + 1
        if size > limit:
            out.append(f"  …（这部分超过 {limit} 字，后面的省略了；要细节请问得更具体）")
            break
        out.append(line)
    return out


def _safe(name: str, fn: Callable[[], list[str]]) -> list[str]:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one broken subject must not cost the owner the whole answer
        log.exception("platform facts: %s failed", name)
        return [f"（{TOPIC_ZH.get(name, name)}：读取失败，这部分没有数据，不要猜）"]


# --------------------------------------------------------------------------- 算力 (machines, ADR-201..204)


def machine_live(m: Machine, now: datetime | None = None) -> dict[str, Any] | None:
    """The api's last look at the machine (written every minute by bookings.monitor_once), when fresh."""
    live = (m.info or {}).get("live")
    if not isinstance(live, dict) or not live.get("at"):
        return None
    try:
        at = datetime.fromisoformat(str(live["at"]))
    except ValueError:
        return None
    return live if (now or _now()) - at < LIVE_FRESH else None


def _online_text(m: Machine, live: dict[str, Any] | None) -> str:
    if live is not None and live.get("online") is not None:
        state = "在线" if live["online"] else "不在线"
        return f"{state}（{when(live['at'])} 查看）"
    last = f"，上次连上 {when(m.last_ok_at)}" if m.last_ok_at else "，从没连上过"
    err = f"，最近的错误：{cut(m.last_error, 120)}" if m.last_error else ""
    return f"在线状态未知（平台这几分钟没有读到）{last}{err}"


def _gpu_text(live: dict[str, Any] | None) -> list[str]:
    gpu = (live or {}).get("gpu")
    if not isinstance(gpu, dict):
        return []
    if not gpu.get("ok"):
        return [f"    GPU：读不到（{cut(gpu.get('error'), 100)}）"]
    cards = "；".join(f"{cut(g.get('name'), 40)} 利用率 {g.get('util')}% "
                     f"显存 {g.get('mem_used')}/{g.get('mem_total')} MiB" for g in gpu.get("gpus") or [])
    procs = "，".join(f"{p.get('user') or '?'} 的 {cut(p.get('name'), 40)}（{p.get('mem')} MiB）"
                     for p in (gpu.get("processes") or [])[:6]) or "没有进程"
    return [f"    GPU（{when(gpu.get('at') or (live or {}).get('at'))}）：{cards}；进程：{procs}"]


def _session_lines(db: Session, row: TerminalSession) -> list[str]:
    agent = row.agent or {}
    origin = ""
    if agent.get("task"):
        t = agent["task"]
        origin = f"，任务 #{t.get('id') if isinstance(t, dict) else t} 的机器阶段"
    elif agent.get("brainstorm"):
        b = agent["brainstorm"]
        origin = f"，头脑风暴「{cut(b.get('title') if isinstance(b, dict) else b, 40)}」"
    state = agent.get("state") or "-"
    who = "Agent 在操作" if row.controller == "agent" else "你（主人）在操作"
    head = (f"    终端 #{row.id}：{'开着' if row.status == 'open' else '已关闭'}，{who}，"
            f"开于 {when(row.created_at)}" + (f"，关于 {when(row.closed_at)}" if row.closed_at else "")
            + (f"（{cut(row.closed_reason, 60)}）" if row.closed_reason else "") + origin)
    lines = [head]
    if agent.get("goal"):
        lines.append(f"      Agent 目标：{cut(agent['goal'], 200)}；状态 {state}，"
                     f"第 {agent.get('steps') or 0}/{agent.get('max_steps') or '-'} 步"
                     + (f"，Agent {agent.get('agent_id')}" if agent.get("agent_id") else ""))
    if row.conversation_id:
        steps = list(db.scalars(select(ConversationMessage)
                                .where(ConversationMessage.conversation_id == row.conversation_id)
                                .order_by(ConversationMessage.id.desc()).limit(40)))
        pending = [m for m in steps if m.role == "operator" and (m.data or {}).get("confirm") == "pending"]
        for m in pending[:2]:
            lines.append(f"      ⚠ 在等你确认一条危险命令：{cut((m.data or {}).get('command'), 160)}"
                         f"（{cut((m.data or {}).get('danger'), 80)}）")
        took = [m for m in steps if m.author == "platform" and "你接管了" in (m.text or "")]
        if took:
            lines.append(f"      你接管过 {len(took)} 次，最近一次 {when(took[0].created_at)}")
        asked = [m for m in steps if m.author == "owner" and (m.data or {}).get("goal") is None and m.kind == "ask"]
        if asked:
            lines.append(f"      你在这个终端问过 Agent {len(asked)} 个问题，最近：{cut(asked[0].text, 100)}")
        summary = next((m for m in steps if m.role == "operator" and (m.data or {}).get("status") in
                        ("done", "need_owner") and m.text), None)
        if summary is not None:
            lines.append(f"      Agent 收尾时说（{when(summary.created_at)}）：{cut(summary.text, 300)}")
    cmds = list(db.scalars(select(TerminalChunk).where(TerminalChunk.session_id == row.id,
                                                       TerminalChunk.source == "agent")
                           .order_by(TerminalChunk.id.desc()).limit(COMMANDS_PER_SESSION)))
    if cmds:
        lines.append("      Agent 敲过的命令（新的在前）：" + " | ".join(
            f"{when(c.created_at, day=False)} {cut(c.data, 100)}" for c in cmds))
    elif row.output_chars:
        lines.append(f"      没有 Agent 的命令（是你自己用的；输出 {row.output_chars} 字，你敲的键不存档）")
    return lines


def machines_overview(db: Session) -> str:
    ms = list(db.scalars(select(Machine).order_by(Machine.id)))
    if not ms:
        return "算力：还没有接入任何机器。"
    now = _now()
    bits = []
    for m in ms:
        live = machine_live(m, now)
        on = "?" if live is None or live.get("online") is None else ("在线" if live["online"] else "离线")
        bits.append(f"{m.name}（#{m.id}，{on}）")
    open_terms = db.scalar(select(func.count()).select_from(TerminalSession)
                           .where(TerminalSession.status == "open")) or 0
    total_terms = db.scalar(select(func.count()).select_from(TerminalSession)) or 0
    warns = sum(len((machine_live(m, now) or {}).get("warnings") or []) for m in ms)
    return (f"算力：{len(ms)} 台机器 {'、'.join(bits)}；终端共 {total_terms} 个，开着 {open_terms} 个；"
            f"时刻表提醒 {warns} 条。")


def machines_block(db: Session, project_ids: list[int] | None = None) -> list[str]:
    from app.services import bookings as bk

    now = _now()
    ms = list(db.scalars(select(Machine).order_by(Machine.id)))
    if not ms:
        return ["算力：还没有接入任何机器（算力页 /machines 可以添加）。"]
    lines = ["算力（ADR-201..204，来源：机器表、终端记录、机器档案、时刻表）："]
    for m in ms:
        info = dict(m.info or {})
        live = machine_live(m, now)
        hw = "，".join(f"{k} {cut(info[k], 80)}" for k in ("gpu", "cpu", "memory", "os_version", "hostname")
                      if info.get(k))
        lines.append(f"- 机器 #{m.id}「{m.name}」：{m.os}，{'SSH' if m.connection == 'ssh' else '小代理'}，"
                     f"{_online_text(m, live)}" + (f"；{hw}" if hw else "") + (f"；备注：{cut(m.notes, 120)}"
                                                                          if m.notes else ""))
        lines += _gpu_text(live)
        for w in (live or {}).get("warnings") or []:
            lines.append(f"    ⚠ 时刻表提醒：{cut(w.get('text'), 200)}")
        cur, nxt = bk.current(db, m.id, now), bk.upcoming(db, m.id, now)
        if cur or nxt:
            lines.append("    预约：" + "；".join(
                x for x in (f"现在是 {cur.who} 的（{bk.span(cur)}，{cut(cur.purpose, 60)}）" if cur else "",
                            f"下一条 {nxt.who} {bk.span(nxt)}（{cut(nxt.purpose, 60)}）" if nxt else "") if x))
        week = db.scalar(select(func.count()).select_from(MachineBooking).where(
            MachineBooking.machine_id == m.id, MachineBooking.cancelled_at.is_(None),
            MachineBooking.start_at >= now - timedelta(days=7))) or 0
        shares = list(db.scalars(select(MachineShare).where(MachineShare.machine_id == m.id,
                                                            MachineShare.revoked_at.is_(None))))
        if week or shares:
            lines.append(f"    近 7 天以来的预约 {week} 条；分享链接 {len(shares)} 个"
                         + (f"（给 {'、'.join(s.label or '未命名' for s in shares)}）" if shares else ""))
        findings = [f for f in info.get("findings") or [] if isinstance(f, dict)]
        if findings:
            lines.append(f"    机器档案（Agent 在这台机器上查到的，共 {len(findings)} 条，新的在前）：")
            for f in findings[:5]:
                src = ""
                if isinstance(f.get("task"), dict):
                    src = f"任务 #{f['task'].get('id')}"
                elif isinstance(f.get("brainstorm"), dict):
                    src = f"头脑风暴「{cut(f['brainstorm'].get('title'), 30)}」"
                lines.append(f"      - {when(f.get('at'))} {f.get('agent', '')}（{src or '来源未记'}"
                             f"{'' if f.get('complete') else '，没做完'}）：{cut(f.get('summary'), 300)}"
                             + (f"；代码在 {f['dir']}" if f.get("dir") else ""))
        else:
            lines.append("    机器档案：还没有 Agent 在这台机器上查过东西。")
        q = (select(TerminalSession).where(TerminalSession.machine_id == m.id)
             .order_by(TerminalSession.id.desc()).limit(SESSIONS_PER_MACHINE))
        total = db.scalar(select(func.count()).select_from(TerminalSession)
                          .where(TerminalSession.machine_id == m.id)) or 0
        rows = list(db.scalars(q))
        lines.append(f"    终端：共 {total} 个" + ("，最近的：" if rows else "，从没开过。"))
        for row in rows:
            lines += _session_lines(db, row)
    lines += machine_runs_block(db, project_ids)
    lines += brainstorm_machine_lines(db)
    return lines


def machine_runs_block(db: Session, project_ids: list[int] | None = None) -> list[str]:
    """ADR-204: tasks whose code ran on a machine, newest first."""
    q = (select(Task).where(or_(Task.metadata_json.has_key("machine_run"),  # noqa: W601 - JSONB ?
                                Task.metadata_json.has_key("machines")))
         .order_by(Task.id.desc()).limit(10))
    if project_ids:
        q = q.where(Task.project_id.in_(project_ids))
    tasks = list(db.scalars(q))
    if not tasks:
        return ["任务在机器上运行（ADR-204）：" + ("这个项目" if project_ids else "") + "还没有任务指定过目标机器。"]
    lines = ["任务在机器上运行（ADR-204，记录也写进任务分支 aiops-machine-runs/task-<id>.md）："]
    for t in tasks:
        lines += machine_runs_lines(db, t)
    return lines


def machine_runs_lines(db: Session, t: Task) -> list[str]:
    """One task's target machines and its machine stage (ADR-204), without the screens."""
    meta = t.metadata_json or {}
    ids = [int(i) for i in meta.get("machines") or [] if str(i).isdigit()]
    names = {m.id: m.name for m in db.scalars(select(Machine).where(Machine.id.in_(ids or [0])))}
    target = "、".join(names.get(i, f"机器 #{i}（已删除）") for i in ids)
    run = meta.get("machine_run") if isinstance(meta.get("machine_run"), dict) else None
    off = "（已关掉机器运行）" if meta.get("machine_off") else ""
    if run is None:
        return [f"- 任务 #{t.id}「{cut(t.title, 50)}」[{t.state}]：目标机器 {target or '-'}{off}，还没在机器上跑过"]
    lines = [f"- 任务 #{t.id}「{cut(t.title, 50)}」[{t.state}]：目标 {target or '-'}{off}，"
             f"第 {run.get('cycle', 1)} 轮代码 {str(run.get('commit_sha') or '')[:8]}，"
             f"{'正在运行' if run.get('active') else '已结束'}，开始 {when(run.get('since'))}"
             + (f"，结束 {when(run.get('ended_at'))}" if run.get("ended_at") else "")]
    for j in run.get("jobs") or []:
        cmds = [s.get("command") for s in j.get("steps") or [] if s.get("command") and not s.get("not_run")]
        lines.append(f"    {j.get('machine')}：{j.get('state')}"
                     + (f"（{cut(j.get('note'), 100)}）" if j.get("note") else "")
                     + (f"，终端 #{j.get('sid')}" if j.get("sid") else "")
                     + f"，执行了 {len(cmds)} 条命令" + (f"，目录 {j.get('dir')}" if j.get("dir") else "")
                     + (f"；结论：{cut(j.get('summary'), 300)}" if j.get("summary") else ""))
    return lines


def brainstorm_machine_lines(db: Session) -> list[str]:
    convs = [c for c in db.scalars(select(Conversation).where(Conversation.kind == "brainstorm")
                                   .order_by(Conversation.id.desc()).limit(40))
             if (c.options or {}).get("machines")]
    if not convs:
        return ["头脑风暴用过的机器：还没有讨论接入过机器。"]
    names = {m.id: m.name for m in db.scalars(select(Machine))}
    lines = ["头脑风暴用过的机器（ADR-203）："]
    for c in convs[:8]:
        ids = [i for i in (c.options or {}).get("machines") or [] if str(i).isdigit()]
        changes = bool((c.options or {}).get("allow_changes"))
        lines.append(f"- 讨论 #{c.id}「{cut(c.title, 50)}」{when(c.created_at)}：机器 "
                     f"{'、'.join(names.get(int(i), f'#{i}') for i in ids if str(i).isdigit()) or '-'}"
                     f"，{'允许改动' if changes else '只看不改'}")
    return lines


# --------------------------------------------------------------------------- projects


def _usage(db: Session, project_id: int | None, since: datetime) -> tuple[int, float]:
    q = select(func.coalesce(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                      + func.coalesce(UsageRecord.output_tokens, 0)), 0),
               func.coalesce(func.sum(UsageRecord.estimated_cost), 0)).where(
        UsageRecord.created_at >= since, UsageRecord.source_accuracy != "simulated")
    if project_id is not None:
        q = q.where(UsageRecord.project_id == project_id)
    tokens, cost = db.execute(q).one()
    return int(tokens or 0), float(cost or 0)


def projects_overview(db: Session) -> str:
    ps = list(db.scalars(select(Project).order_by(Project.id)))
    if not ps:
        return "项目：还没有。"
    return f"项目：{len(ps)} 个（" + "、".join(f"#{p.id} {cut(p.name, 30)}" for p in ps[:12]) + "）。"


def projects_block(db: Session, only: list[Project]) -> list[str]:
    from app.services import incubator, proof

    ps = only or list(db.scalars(select(Project).order_by(Project.id)))
    lines = ["项目（来源：项目设置、任务表、用量记录）："]
    week = _now() - timedelta(days=7)
    for p in ps[:12]:
        counts: dict[str, int] = {str(k): int(v) for k, v in db.execute(
            select(Task.state, func.count()).where(Task.project_id == p.id).group_by(Task.state)).all()}
        tokens, cost = _usage(db, p.id, week)
        lines.append(f"- 项目 #{p.id}「{p.name}」：仓库 {cut(p.repo_url, 100) or '平台本地示例仓库'}，分支 "
                     f"{p.default_branch}；任务 " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "无")
                     + f"；近 7 天 {tokens:,} token，约 ${cost:.2f}")
        if p.description:
            lines.append(f"    目标/说明：{cut(p.description, 300)}")
        data = incubator.record(p)
        if data:
            budget, used = incubator.token_budget(db, data), incubator.tokens_used(db, p, data)
            lines.append(f"    孵化：阶段 {data.get('stage')}，自 {when(data.get('since'))}；"
                         f"token 预算 {budget:,}，已用 {used:,}")
        ci = proof.record(p)
        if ci.get("enabled"):
            runs = ci.get("runs") or []
            last = runs[0] if runs else None
            lines.append("    本机 CI：开着" + (
                f"，最近一次 {when(last.get('finished_at') or last.get('requested_at'))} "
                f"{str(last.get('sha') or '')[:8]} {last.get('status')}"
                + (f"（{last.get('reason')}）" if last.get("reason") else "") if last else "，还没跑过"))
        delivered = list(db.scalars(select(Task).where(Task.project_id == p.id, Task.state == "completed")
                                    .order_by(Task.updated_at.desc()).limit(3)))
        if delivered:
            lines.append("    最近交付：" + "；".join(
                f"#{t.id} {cut(t.title, 40)}（{when(t.updated_at)}"
                + (f"，PR {(t.metadata_json or {}).get('pull_request_url')}"
                   if (t.metadata_json or {}).get("pull_request_url") else "") + "）" for t in delivered))
    return lines


# --------------------------------------------------------------------------- usage and cost


def usage_overview(db: Session) -> str:
    tokens, cost = _usage(db, None, _now() - timedelta(days=7))
    return f"用量：近 7 天 {tokens:,} token，估算 ${cost:.2f}（模拟的不算）。"


def usage_block(db: Session) -> list[str]:
    from app.services import portfolio

    now = _now()
    lines = ["用量与成本（来源：任务运行和对话等的用量记录；读缓存按十分之一计，ADR-189）："]
    for label, days in (("近 24 小时", 1), ("近 7 天", 7), ("近 30 天", 30)):
        tokens, cost = _usage(db, None, now - timedelta(days=days))
        lines.append(f"- {label}：{tokens:,} token，估算 ${cost:.2f}")
    since = now - timedelta(days=7)
    talk = db.scalar(select(func.sum(func.coalesce(UsageRecord.input_tokens, 0)
                                     + func.coalesce(UsageRecord.output_tokens, 0)))
                     .where(UsageRecord.source != "run", UsageRecord.created_at >= since,
                            UsageRecord.source_accuracy != "simulated"))
    if talk:
        lines.append(f"- 近 7 天里对话、头脑风暴、视频总结等共 {int(talk):,} token（只记账，不算进每日上限）")
    tok = func.coalesce(UsageRecord.input_tokens, 0) + func.coalesce(UsageRecord.output_tokens, 0)
    by_project = db.execute(select(Project.name, func.sum(tok), func.sum(UsageRecord.estimated_cost))
                            .join(Project, Project.id == UsageRecord.project_id)
                            .where(UsageRecord.created_at >= since, UsageRecord.source_accuracy != "simulated")
                            .group_by(Project.name).order_by(func.sum(tok).desc()).limit(8)).all()
    if by_project:
        lines.append("- 近 7 天按项目：" + "；".join(f"{n} {int(t or 0):,} token ${float(c or 0):.2f}"
                                               for n, t, c in by_project))
    by_model = db.execute(select(UsageRecord.provider, UsageRecord.model, func.sum(tok))
                          .where(UsageRecord.created_at >= since, UsageRecord.source_accuracy != "simulated")
                          .group_by(UsageRecord.provider, UsageRecord.model).order_by(func.sum(tok).desc())
                          .limit(6)).all()
    if by_model:
        lines.append("- 近 7 天按模型：" + "；".join(f"{p}/{m} {int(t or 0):,}" for p, m, t in by_model))
    board = portfolio.cost_board(db, now)
    q = board.get("quota") or {}
    if board.get("projects"):
        lines.append(f"- 孵化成本看板：共 {board['total_tokens']:,} token（近 30 天 {board['total_tokens_30d']:,}），"
                     f"${board['total_cost_usd']}；孵化 24 小时额度 {q.get('used', '-')}/{q.get('cap', '-')}")
        for r in board["projects"][:6]:
            lines.append(f"    {r['name']}（{r['stage']}）：{r['tokens']:,} token / 预算 {r['token_budget']:,}，"
                         f"最近评分 {r['latest_score'] if r['latest_score'] is not None else '-'}")
    return lines


# --------------------------------------------------------------------------- CI and delivery


def ci_overview(db: Session) -> str:
    from app.services import proof

    st = proof.agent_status(db)
    return ("本机 CI：代理" + ("在线" if st["online"] else "不在线")
            + (f"（{st['runner']}，上次 {when(st['last_seen'])}）" if st.get("last_seen") else "（从没连上过）") + "。")


def ci_block(db: Session, only: list[Project]) -> list[str]:
    from app.services import proof

    st = proof.agent_status(db)
    lines = ["本机 CI 与交付（来源：本机 CI 记录、任务交付事件）：",
             f"- 本机 CI 代理：{'在线' if st['online'] else '不在线'}，{st['runner'] or '-'}，"
             f"上次联系 {when(st['last_seen'])}，环境 {cut(st.get('env'), 60) or '-'}"]
    for p in only or list(db.scalars(select(Project).order_by(Project.id))):
        ci = proof.record(p)
        if not ci.get("enabled"):
            continue
        lines.append(f"- 项目「{p.name}」最近的 CI：")
        for r in (ci.get("runs") or [])[:6]:
            lines.append(f"    {when(r.get('finished_at') or r.get('requested_at'))} {str(r.get('sha') or '')[:8]} "
                         f"{r.get('status')} {cut(r.get('reason'), 60)}"
                         + (f"，{r.get('duration_s')} 秒" if r.get("duration_s") else ""))
    q = select(TaskEvent).where(TaskEvent.event_type == "task.delivered").order_by(TaskEvent.id.desc()).limit(8)
    if only:
        q = q.where(TaskEvent.project_id.in_([p.id for p in only]))
    for e in db.scalars(q):
        pl = e.payload or {}
        sha = str(pl.get("merge_commit_sha") or pl.get("pushed_sha") or "")[:8]
        lines.append(f"- {when(e.created_at)} 任务 #{e.task_id} 交付："
                     + (f"PR {pl['pull_request_url']}" if pl.get("pull_request_url")
                        else f"合并到 {pl.get('branch')} {sha}"))
    return lines


# --------------------------------------------------------------------------- learning


def learning_overview(db: Session) -> str:
    since = _now() - timedelta(days=30)
    n = db.scalar(select(func.count()).select_from(TaskRetro).where(TaskRetro.created_at >= since)) or 0
    active = db.scalar(select(func.count()).select_from(Lesson).where(Lesson.status == "active",
                                                                      Lesson.merged_into.is_(None))) or 0
    return f"复盘与经验：近 30 天复盘 {n} 条，经验库在用 {active} 条。"


def learning_block(db: Session, only: list[Project]) -> list[str]:
    q = select(TaskRetro).order_by(TaskRetro.id.desc()).limit(8)
    if only:
        q = q.where(TaskRetro.project_id.in_([p.id for p in only]))
    lines = ["复盘与经验（来源：任务结束时写的复盘、经验库，ADR-140/166）："]
    for r in db.scalars(q):
        lines.append(f"- 任务 #{r.task_id} 复盘（{when(r.created_at)}）：{r.outcome}，{r.score} 分，{r.rounds} 轮，"
                     f"{'一次通过' if r.first_pass else '有返工'}，阻断问题 {r.blocking_findings}，"
                     f"{int(r.tokens):,} token ${float(r.cost_usd):.2f}"
                     + (f"；不足：{cut('；'.join(r.shortfalls), 160)}" if r.shortfalls else ""))
    lq = (select(Lesson).where(Lesson.status == "active", Lesson.merged_into.is_(None))
          .order_by(Lesson.hits.desc(), Lesson.id.desc()).limit(8))
    for x in db.scalars(lq):
        lines.append(f"- 经验 #{x.id}（出现 {x.hits} 次，用过 {x.applied}，帮上 {x.helped}，又犯 {x.repeats}）："
                     f"{cut(x.title or x.text, 160)}")
    return lines


# --------------------------------------------------------------------------- ideas and incubation


def incubator_overview(db: Session) -> str:
    from app.services import ideas, incubator

    pool = ideas.pool(db)
    proposed = sum(1 for i in pool if i.get("status") == "proposed")
    inc = [p for p in db.scalars(select(Project)) if incubator.record(p)]
    return f"点子与孵化：点子池 {len(pool)} 个（待你拍板 {proposed}），孵化项目 {len(inc)} 个。"


def incubator_block(db: Session) -> list[str]:
    from app.services import ideas, incubator

    lines = ["点子与孵化（来源：点子池、孵化记录，ADR-147/150）："]
    pool = ideas.pool(db)
    order = {"proposed": 0, "pool": 1, "founded": 2, "dropped": 3}
    for i in sorted(pool, key=lambda i: (order.get(str(i.get("status")), 4), -(i.get("score") or 0)))[:10]:
        lines.append(f"- 点子 #{i.get('id')} [{i.get('status')}] {cut(i.get('title'), 60)}，评分 "
                     f"{i.get('score') if i.get('score') is not None else '-'}，来自 {i.get('source')}，"
                     f"{when(i.get('created_at'))}"
                     + (f"，已立项为项目 #{i['project_id']}" if i.get("project_id") else ""))
    for p in db.scalars(select(Project).order_by(Project.id)):
        data = incubator.record(p)
        if not data:
            continue
        ev = [e for e in data.get("evaluations") or [] if isinstance(e, dict)]
        hist = [h for h in data.get("history") or [] if isinstance(h, dict)][-2:]
        lines.append(f"- 孵化项目 #{p.id}「{p.name}」：{data.get('stage')}，自 {when(data.get('since'))}"
                     + (f"，最近评分 {ev[-1].get('score')}" if ev else "")
                     + ("；最近变化：" + "；".join(f"{when(h.get('at'))} {h.get('from')}→{h.get('to')} "
                                              f"{cut(h.get('reason'), 60)}" for h in hist) if hist else ""))
    return lines


# --------------------------------------------------------------------------- approvals and attention


def approvals_block(db: Session) -> list[str]:
    rows = list(db.execute(select(Approval, Task.title).join(Task, Task.id == Approval.task_id)
                           .where(Approval.status == "pending").order_by(Approval.id).limit(12)).all())
    if not rows:
        return ["审批：现在没有在等你的审批。"]
    lines = ["在等你的审批（来源：审批箱）："]
    for a, title in rows:
        lines.append(f"- 审批 #{a.id}：任务 #{a.task_id}「{cut(title, 50)}」，类别 {a.category}，"
                     f"{when(a.created_at)} 提出" + (f"，{when(a.expires_at)} 过期" if a.expires_at else ""))
    return lines


def attention_block(db: Session) -> list[str]:
    from app.services import explain
    from app.services.attention import attention_items

    items = attention_items(db)
    lines = [f"需要注意（来源：总览的“需要注意”，共 {len(items)} 条）："]
    for it in items[:12]:
        extra = "，".join(f"{k} {cut(v, 80)}" for k, v in it.items()
                         if k not in ("kind", "severity") and v not in (None, "", [], {}))
        lines.append(f"- [{it.get('severity')}] {it.get('kind')}：{extra}")
    stopped = list(db.scalars(select(Task).where(Task.state.in_(("failed", "blocked")))
                              .order_by(Task.updated_at.desc()).limit(6)))
    for t in stopped:
        card = explain.explain(db, t) or {}
        if card.get("headline") or card.get("cause"):
            lines.append(f"- 任务 #{t.id} [{t.state}] 停下：{cut(card.get('headline'), 80)}；原因 "
                         f"{cut(card.get('cause'), 200)}；怎么修改 {cut(card.get('fix'), 200)}")
    return lines


# --------------------------------------------------------------------------- agents, brainstorms, orders


def agents_settings_block(db: Session, project_id: int | None) -> list[str]:
    from app.services import preferred

    lines = ["Agent 设置（来源：设置页，ADR-164/200）："]
    main = preferred.resolve(db, project_id)
    if main.get("agent"):
        lines.append(f"- 主力开发 Agent：{main['agent']}，模型 {main.get('model') or '它自己的设置'}，"
                     f"占比 {main.get('share')}%（"
                     + ("项目自己的设置" if main.get("source") == "project" else "平台设置") + "）")
    else:
        lines.append("- 主力开发 Agent：没设（全自动分派）")
    for a in db.scalars(select(AgentInstance).order_by(AgentInstance.id)):
        cfg = a.config_json or {}
        lines.append(f"- {a.id}（{a.display_name}）：模型 {cfg.get('model') or '账号默认'}，思考强度 "
                     f"{cfg.get('effort') or '模型默认'}，并发 {a.max_concurrency}，"
                     f"{'启用' if a.enabled else '停用'}")
    return lines


def brainstorm_block(db: Session) -> list[str]:
    convs = list(db.scalars(select(Conversation).where(Conversation.kind == "brainstorm")
                            .order_by(Conversation.id.desc()).limit(8)))
    if not convs:
        return ["头脑风暴：还没有讨论。"]
    lines = ["头脑风暴（来源：头脑风暴页）："]
    for c in convs:
        summary = db.scalar(select(ConversationMessage).where(ConversationMessage.conversation_id == c.id,
                                                              ConversationMessage.role == "summarizer",
                                                              ConversationMessage.status == "done")
                            .order_by(ConversationMessage.id.desc()).limit(1))
        lines.append(f"- 讨论 #{c.id}「{cut(c.title, 60)}」{when(c.created_at)}"
                     + (f"；总结：{cut(summary.text, 300)}" if summary is not None else "；还没有总结"))
    return lines


def orders_block(db: Session) -> list[str]:
    convs = list(db.scalars(select(Conversation).where(Conversation.kind.in_(("task", "question")))
                            .order_by(Conversation.id.desc()).limit(10)))
    if not convs:
        return ["以前的指令：没有。"]
    lines = ["最近的指令和提问（来源：指令与回答页）："]
    for c in convs:
        lines.append(f"- 对话 #{c.id} {when(c.created_at)} [{'提问' if c.kind == 'question' else '任务'}] "
                     f"{cut(c.title, 80)}")
    return lines


def upgrade_block(db: Session) -> list[str]:
    from app.services import upgrade

    v = upgrade.view(db)
    lines = ["升级（来源：自动升级记录，ADR-186）：",
             f"- 自动升级 {'开着' if v['enabled'] else '关着'}；升级程序 {'在线' if v['online'] else '不在线'}，"
             f"上次 {when(v['last_seen'])}；现在版本 {str(v.get('head') or '')[:8] or '-'}，"
             f"落后 main {v.get('behind', 0)} 个提交"]
    for h in (v.get("history") or [])[:5]:
        if isinstance(h, dict):
            lines.append(f"- {when(h.get('at'))} {str(h.get('from') or '')[:8]}→{str(h.get('to') or '')[:8]} "
                         f"{'成功' if h.get('ok') else '失败'} {cut(h.get('message'), 100)}")
    lines.append("- 数据库备份和手动重建（可以重建）在主人电脑上做，平台里没有这份记录。")
    return lines


def phone_block(db: Session) -> list[str]:
    from app.services import notify, webpush

    devices = webpush.devices(db)
    phone = db.get(AppSetting, "phone_access")
    return ["手机推送（来源：设置页）：",
            f"- 推送 {'开着' if notify.enabled(db) else '关着'}；登记的设备 {len(devices)} 个"
            + (f"（{'、'.join(cut(d.get('label'), 20) for d in devices[:5])}）" if devices else "")
            + f"；现在{'是' if notify.in_quiet_hours(db) else '不是'}安静时段",
            f"- 手机访问：{'已开启' if phone is not None and (phone.value or {}).get('url') else '没开启或没记录'}",
            "- 发过哪些推送：平台不存推送记录，答不了具体哪条推送了。"]


# --------------------------------------------------------------------------- putting it together


OVERVIEWS: list[tuple[str, Callable[[Session], str]]] = [
    ("machines", machines_overview), ("projects", projects_overview), ("usage", usage_overview),
    ("ci", ci_overview), ("learning", learning_overview), ("incubator", incubator_overview),
]


def _one_line(fn: Callable[[Session], str], db: Session) -> Callable[[], list[str]]:
    return lambda: [fn(db)]


def build(db: Session, project_id: int | None, owner_text: str) -> tuple[str, list[str]]:
    """(text, subjects given in detail) to add after the ADR-139 status."""
    topics = topics_for(db, owner_text)
    said = mentioned_projects(db, owner_text)   # named in the question: narrows machine runs too
    named = said
    if project_id and not named:
        p = db.get(Project, project_id)
        named = [p] if p is not None else []
    pids = [p.id for p in named]
    lines = ["", "Overview of everything else on the platform (one line each; ask-specific detail below):"]
    for name, fn in OVERVIEWS:
        lines += _safe(name, _one_line(fn, db))
    blocks: dict[str, Callable[[], list[str]]] = {
        "machines": lambda: machines_block(db, None),
        "projects": lambda: projects_block(db, named),
        "usage": lambda: usage_block(db),
        "ci": lambda: ci_block(db, named),
        "learning": lambda: learning_block(db, named),
        "incubator": lambda: incubator_block(db),
        "approvals": lambda: approvals_block(db),
        "attention": lambda: attention_block(db),
        "agents": lambda: agents_settings_block(db, pids[0] if pids else None),
        "brainstorm": lambda: brainstorm_block(db),
        "upgrade": lambda: upgrade_block(db),
        "orders": lambda: orders_block(db),
        "phone": lambda: phone_block(db),
    }
    if said:   # "how does project X use the machines": only X's machine runs
        blocks["machines"] = lambda: machines_block(db, [p.id for p in said])
    size = 0
    given: list[str] = []
    for t in topics:
        part = _capped(_safe(t, blocks[t]))
        size += sum(len(x) + 1 for x in part)
        if size > DETAIL_CHARS:
            lines.append(f"（{TOPIC_ZH[t]}的细节放不下了，没有给你；如果要用，请让主人单独问。）")
            continue
        lines += [""] + part
        given.append(t)
    missing = [TOPIC_ZH[k] for k in TOPICS if k not in given]
    lines += ["", "Subjects given in detail: " + ("、".join(TOPIC_ZH[k] for k in given) or "none")
              + "。Not given in detail (only the overview line, if any): " + "、".join(missing) + "."]
    return "\n".join(lines), given
