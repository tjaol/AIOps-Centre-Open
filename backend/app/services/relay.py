"""一句话安排接力 (ADR-267): "Claude 做完让 Codex 查，改到没问题再叫我" in one conversation.

One agent makes the change in the conversation's worktree, one of another provider checks exactly what is in that
worktree now, the first one fixes what was found, and so on: at most ``ROUNDS`` checks, then the owner is asked.
Between the two nothing has to be copied by hand: the checker gets the diff, the files, what the owner confirmed and
said, and the earlier findings. At the end there is one result card and one push, or, when the owner said so, the
change goes straight to the platform's delivery (tests, independent review, merge).

The state is on ``conversation.options.relay`` and mirrored on its card. Each step is a normal reply of the
conversation, so stop, permission cards, retries and a dead worker behave as they do in any chat.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentInstance, Conversation, ConversationMessage
from app.services import cards
from app.services.errors import DomainError

ROUNDS = 3
KEY = "relay"
MAKE, CHECK = "relay_make", "relay_check"
_MINOR = ("minor", "info")

_CHECK = r"(检查|核查|复查|审核|审查|审一下|审|查|把关|过一遍|看一遍|review|check)"
_MERGE = re.compile(r"(直接|自动)(合并|交付|上线)|不用(再)?叫我|merge (it )?(right )?away", re.I)


def state(conv: Conversation) -> dict[str, Any]:
    return dict((conv.options or {}).get(KEY) or {})


def active(conv: Conversation) -> bool:
    return state(conv).get("state") == "running"


# --------------------------------------------------------------------------- understanding the sentence


def _mentions(text: str, agents: list[AgentInstance]) -> list[tuple[int, AgentInstance]]:
    """Agents named in the text by position: "Claude A", "codex-01", or just the maker's name ("Claude")."""
    low, found = text.lower(), {}
    for a in agents:
        for name in (a.display_name or "", a.id):
            at = low.find(name.lower()) if name else -1
            if at >= 0:
                found[at] = a
    for word, provider in (("claude", "claude_code"), ("克劳德", "claude_code"), ("codex", "codex")):
        for m in re.finditer(word, low):
            if m.start() not in found:
                pick = next((a for a in agents if a.provider_id == provider), None)
                if pick is not None:
                    found[m.start()] = pick
    return sorted(found.items(), key=lambda x: x[0])


def _agents(session: Session, conv_project: int | None) -> list[AgentInstance]:
    from app.services.conversations import _eligible

    return [a for a in session.scalars(select(AgentInstance).order_by(AgentInstance.id))
            if _eligible(a, "develop", conv_project) or _eligible(a, "review", conv_project)]


def parse(session: Session, project_id: int | None, text: str, current: str | None = None) -> dict[str, Any] | None:
    """{"maker", "checker", "merge"} when the owner arranges a relay in words, else None. Only a sentence that names
    who checks: "Claude 做，Codex 查", "做完让 Codex 审一下，改到没问题再叫我"."""
    if not re.search(_CHECK, text, re.I):
        return None
    agents = _agents(session, project_id)
    named = _mentions(text, agents)
    checker = maker = None
    for at, agent in named:
        end = next((p for p, _ in named if p > at), len(text))
        part = re.split(r"[，,。；;\n]", text[at:min(end, at + 60)])[0]
        if checker is None and re.search(_CHECK, part, re.I):
            checker = agent
        elif maker is None and re.search(r"做|写|改|实现|开发|build|make|write", part, re.I):
            maker = agent
    if checker is None:
        return None
    # "让 Codex 查一下日志" is an errand for one agent, not a relay: something has to be made first
    if maker is None and not re.search(
            r"(做完|写完|改完|弄完|完成)(了|后|以后|之后)?.{0,6}(让|叫|请|给|交给)|改到|再叫我|afterwards|then", text):
        return None
    if maker is None or maker.id == checker.id:
        now = next((a for a in agents if a.id == current and a.id != checker.id), None)
        maker = now if now is not None and now.provider_id != checker.provider_id else next(
            (a for a in agents if a.provider_id != checker.provider_id and "develop" in (a.capabilities or [])), None)
    if maker is None:
        return None
    return {"maker": maker.id, "checker": checker.id, "merge": bool(_MERGE.search(text))}


# --------------------------------------------------------------------------- steps


def begin(session: Session, conv: Conversation, *, maker: str | None, checker: str | None, merge: bool) -> None:
    """The owner's words are already in the conversation; the first agent starts."""
    from app.services import chat_work
    from app.services import conversations as conv_svc

    if not conv.project_id:
        raise DomainError("接力要改代码，先给这段对话选一个项目。", code="no_project")
    if active(conv):
        raise DomainError("这段对话里已经有一场接力在跑，先停下它。", code="relay_running", status=409)
    make = session.get(AgentInstance, maker or conv.developer_agent_id or "") or conv_svc.pick_agent(
        session, conv.project_id, "develop")
    if make is None or not make.enabled:
        raise DomainError("没有可用的 Agent 来做。", code="agent_unavailable")
    look = session.get(AgentInstance, checker) if checker else conv_svc.pick_agent(
        session, conv.project_id, "review", exclude={make.id}, exclude_provider=make.provider_id)
    if look is None or not look.enabled or look.id == make.id:
        raise DomainError("没有另一个可用的 Agent 来查。", code="no_reviewer")
    conv_svc.change(session, conv.id, developer_agent_id=make.id)
    conv.reviewer_agent_id = look.id
    if (conv.options or {}).get("chat_mode") not in chat_work.WORK_MODES:
        conv_svc.change(session, conv.id, mode="auto")   # its own worktree; what only a person may allow still asks
    msg = cards.post(session, conv, {"type": KEY}, "接力开始")
    conv.options = {**(conv.options or {}), "preview_shown": False,
                    KEY: {"state": "running", "maker": make.id, "checker": look.id, "merge": merge, "round": 0,
                          "max": ROUNDS, "steps": [], "findings": [], "card_id": msg.id, "note": ""}}
    _make(session, conv)


def _save(session: Session, conv: Conversation, **changes: Any) -> dict[str, Any]:
    st = {**state(conv), **changes}
    conv.options = {**(conv.options or {}), KEY: st}
    msg = session.get(ConversationMessage, int(st["card_id"]))
    if msg is not None:
        steps = [{**x, "agent_name": cards.names(session, x["agent_id"])[0]} for x in st["steps"]]
        maker, checker = cards.names(session, st["maker"], st["checker"])
        head = {"running": f"接力：{maker} 做，{checker} 查，改到没问题再叫人", "finished": "接力做完了",
                "stopped": "接力停下了", "need_owner": "接力停下了，等决定"}[st["state"]]
        cards.update(session, msg, {"state": st["state"], "steps": steps, "findings": st["findings"],
                                    "round": st["round"], "max": st["max"], "merge": st["merge"], "note": st["note"],
                                    "maker": st["maker"], "maker_name": maker, "checker": st["checker"],
                                    "checker_name": checker},
                     f"{head}。" + (st["note"] or ""))
    return st


def _step(session: Session, conv: Conversation, kind: str, agent_id: str) -> None:
    st = state(conv)
    _save(session, conv, steps=[*st["steps"], {"kind": kind, "agent_id": agent_id, "state": "running", "note": ""}])


def _end_step(session: Session, conv: Conversation, state_: str, note: str = "") -> None:
    steps = [dict(x) for x in state(conv)["steps"]]
    if steps:
        steps[-1].update(state=state_, note=note)
    _save(session, conv, steps=steps)


def _make(session: Session, conv: Conversation) -> None:
    from app.services import conversations as conv_svc

    _step(session, conv, "make", state(conv)["maker"])
    msg = conv_svc._queue_reply(session, conv, "developer", "answer", purpose="follow_up")
    if msg is not None:
        msg.data = {**(msg.data or {}), KEY: MAKE}


def _check(session: Session, conv: Conversation) -> None:
    from app.services import conversations as conv_svc

    _step(session, conv, "check", state(conv)["checker"])
    msg = conv_svc._queue_reply(session, conv, "reviewer", "review", purpose=CHECK)
    if msg is not None:
        msg.data = {**(msg.data or {}), KEY: CHECK}


def _unread(session: Session, conv: Conversation, after: int) -> bool:
    """Did the owner write something the maker has not read?"""
    return session.scalar(select(ConversationMessage.id).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner",
        ConversationMessage.id > after, ~ConversationMessage.data.has_key("steered")).limit(1)) is not None


def takes_words(session: Session, conv: Conversation) -> bool:
    """follow_up during a relay: the words are read by the maker now, or at its next step. A maker that has not begun
    is moved behind them."""
    if not active(conv):
        return False
    waiting = session.scalar(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.status == "pending",
        ConversationMessage.data[KEY].astext == MAKE).with_for_update(skip_locked=True).limit(1))
    if waiting is not None:
        data = {k: v for k, v in (waiting.data or {}).items() if k in ("purpose", KEY)}
        new = ConversationMessage(conversation_id=conv.id, author="agent", agent_id=waiting.agent_id, role=waiting.role,
                                  kind=waiting.kind, status="pending", data=data)
        session.delete(waiting)
        session.add(new)
        session.flush()
    return True


def after_reply(session: Session, conv: Conversation, msg: ConversationMessage, result: dict[str, Any]) -> None:
    """One step of the relay ended: done, stopped or given up (called with the reply's transaction still open)."""
    step = (msg.data or {}).get(KEY)
    if not step or not active(conv):
        return
    if (msg.data or {}).get("stopped") or msg.status == "skipped":
        _end_step(session, conv, "stopped")
        _save(session, conv, state="stopped", note="你叫停了它，已经改的都还在。")
        return
    if msg.status == "failed":
        _end_step(session, conv, "failed", msg.text[:200])
        _ask_owner(session, conv, f"{cards.names(session, msg.agent_id)[0]} 没能做完这一步：{msg.text[:200]}")
        return
    if step == MAKE:
        _made(session, conv, msg)
    else:
        _checked(session, conv, msg, result)


def check_context(session: Session, conv: Conversation) -> dict[str, Any]:
    """What the checker is given besides the diff and the files: the owner's words, what was confirmed, and what the
    maker was asked to fix."""
    from app.services import align

    words = [m.text[:4000] for m in session.scalars(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner")
        .order_by(ConversationMessage.id))]
    st = state(conv)
    kept = align.prompt_lines((conv.options or {}).get("agreed"))
    return {"task": {"id": f"对话 {conv.id}", "title": conv.title, "description": words[0] if words else conv.title,
                     **({"owner_words": words[1:][-20:]} if words[1:] else {}), **({"agreed": kept} if kept else {})},
            "cycle": st["round"], "test_result": {"not_run": True},
            "earlier_findings": [f for f in st["findings"] if f["state"] == "fixed" and f["round"] == st["round"] - 1],
            "scenario": (conv.options or {}).get("mock_scenario", "")}


def fix_words(conv: Conversation) -> str:
    """The checker's findings for the maker, in its next prompt."""
    todo = [f for f in state(conv).get("findings") or [] if f["state"] == "open"]
    if not todo:
        return ""
    return ("Another agent checked your change. Fix each of these, or say why one is wrong:\n" + "\n".join(
        f"- [{f['severity']}] {f['file'] or '?'}: {f['summary']}"
        + (f" (suggestion: {f['suggestion']})" if f["suggestion"] else "") for f in todo))


def _made(session: Session, conv: Conversation, msg: ConversationMessage) -> None:
    from app.services import chat_work

    st = state(conv)
    _end_step(session, conv, "done")
    if cards.find(session, conv.id, "align", states=("open", "redraft")):
        _save(session, conv, note="等你看一眼草图，看过就开工。")
        return
    if _unread(session, conv, msg.id):
        _make(session, conv)
        return
    if not chat_work.undelivered(conv):
        _finish(session, conv, warn="没有改任何文件，所以没有让另一个 Agent 查。")
        return
    _save(session, conv, round=int(st["round"]) + 1,
          findings=[{**f, "state": "fixed" if f["state"] == "open" else f["state"]} for f in st["findings"]])
    _check(session, conv)


def _checked(session: Session, conv: Conversation, msg: ConversationMessage, result: dict[str, Any]) -> None:
    st = state(conv)
    found = [{"severity": str(f.get("severity") or "major"), "file": str(f.get("file") or ""),
              "summary": str(f.get("summary") or "")[:500], "suggestion": str(f.get("suggestion") or "")[:500],
              "round": st["round"], "state": "open"} for f in result.get("findings") or []][:20]
    must = [f for f in found if f["severity"] not in _MINOR]
    passed = result.get("verdict") == "pass" or (result.get("verdict") == "changes_requested" and found and not must)
    for f in found:
        if passed or f["severity"] in _MINOR:
            f["state"] = "minor"
    earlier = [f for f in st["findings"] if f["summary"] not in {x["summary"] for x in found}]
    _end_step(session, conv, "done", "没有问题" if passed else f"找到 {len(must) or len(found)} 处要改")
    _save(session, conv, findings=[*earlier, *found])
    if _unread(session, conv, _last_make(session, conv)):
        _make(session, conv)
    elif passed:
        _finish(session, conv)
    elif result.get("verdict") == "blocked":
        _ask_owner(session, conv, f"{cards.names(session, st['checker'])[0]} 说没法往下查：{msg.text[:300]}")
    elif st["round"] >= st["max"]:
        _ask_owner(session, conv, f"查了 {st['round']} 轮还有 {len(must) or len(found)} 处没过，先停下等你决定。")
    else:
        _make(session, conv)


def _last_make(session: Session, conv: Conversation) -> int:
    return session.scalar(select(ConversationMessage.id).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.data[KEY].astext == MAKE,
        ConversationMessage.status == "done").order_by(ConversationMessage.id.desc()).limit(1)) or 0


def _ask_owner(session: Session, conv: Conversation, note: str) -> None:
    from app.services import notify

    _save(session, conv, state="need_owner", note=note)
    notify.collect_page(session, "接力停下了，等你决定", f"{conv.title[:100]}\n{note[:200]}", f"/answers/{conv.id}",
                        "work.relay")


def _finish(session: Session, conv: Conversation, warn: str = "") -> None:
    from app.services import chat_work, midway
    from app.services import conversations as conv_svc

    st = _save(session, conv, state="finished")
    maker, checker = cards.names(session, st["maker"], st["checker"])
    changed = chat_work.changes(conv, patches=False) if chat_work.undelivered(conv) else None
    checks = sum(1 for x in st["steps"] if x["kind"] == "check" and x["state"] == "done")
    lines = [f"{maker} 做，{checker} 查了 {checks} 次" if checks else f"{maker} 做，没有查"]
    fixed = sum(1 for f in st["findings"] if f["state"] == "fixed")
    minor = sum(1 for f in st["findings"] if f["state"] == "minor")
    still = sum(1 for f in st["findings"] if f["state"] == "open")
    if fixed or minor or still:
        lines.append("、".join(x for x in (f"改掉 {fixed} 处问题" if fixed else "",
                                          f"{still} 处还没改" if still else "",
                                          f"{minor} 处小问题没改" if minor else "") if x))
    if changed:
        lines.append(f"改了 {len(changed['files'])} 个文件，+{changed['added']} −{changed['removed']}")
    if st["merge"] and changed and not warn and not still:
        chat_work.deliver(session, conv.id, "")
        conv_svc._say(session, conv, "按你说的直接交付：平台再跑一遍测试和独立审核，通过就合并。")
        return
    view = midway.final(str(chat_work.path(int(conv.project_id or 0), conv.id)))
    cards.post_result(session, conv, lines=lines, view=view, agreed=(conv.options or {}).get("agreed"), warn=warn)


# --------------------------------------------------------------------------- what else happens to it


def replace_maker(conv: Conversation, agent_id: str) -> None:
    """The maker is off or unhealthy: another agent goes on in the same worktree."""
    conv.developer_agent_id = agent_id
    conv.options = {**(conv.options or {}), KEY: {**state(conv), "maker": agent_id}}


def after_align(session: Session, conv: Conversation) -> bool:
    if not active(conv):
        return False
    _save(session, conv, note="")
    _make(session, conv)
    return True


def stop(session: Session, conv: Conversation) -> bool:
    """停下: the running step ends within a second; what was changed stays."""
    if not active(conv):
        return False
    from app.services import conversations as conv_svc

    _end_step(session, conv, "stopped")
    _save(session, conv, state="stopped", note="你叫停了它，已经改的都还在。")   # before stop(), which asks again
    conv_svc.stop(session, conv.id)
    return True


def again(session: Session, conv: Conversation, text: str, *, wrong: bool = False) -> None:
    """差一点 / 不对 on the result: the same two agents go on with the owner's words."""
    from app.services import conversations as conv_svc

    session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask",
                                    text=("方向不对：" if wrong else "差一点：") + text, data={}))
    session.flush()
    conv_svc._say(session, conv, "收到，接着改，改好再查一遍才叫你。")
    _save(session, conv, state="running", round=0, max=ROUNDS, note="", steps=[], findings=[])
    _make(session, conv)


def answer(session: Session, conv: Conversation, msg: ConversationMessage, action: str, text: str) -> None:
    from app.services import conversations as conv_svc

    st = state(conv)
    if st.get("card_id") != msg.id or st["state"] not in ("running", "need_owner"):
        raise DomainError("这场接力已经结束了。", code="card_closed", status=409)
    running = st["state"] == "running"
    if action == "stop":
        if not stop(session, conv):
            _save(session, conv, state="stopped", note="停在这里，已经改的都还在。")
    elif action == "show":   # 现在就给我看
        if running:
            _end_step(session, conv, "stopped")
            _save(session, conv, state="finished")
            conv_svc.stop(session, conv.id)
        still = [f for f in st["findings"] if f["state"] == "open"]
        _finish(session, conv, warn=f"还有 {len(still)} 处没改完。" if still else "你要求先看，没有等它查完。")
    elif action == "more" and not running:   # another ROUNDS checks
        if text.strip():
            session.add(ConversationMessage(conversation_id=conv.id, author="owner", kind="ask", text=text.strip(),
                                            data={}))
            session.flush()
        _save(session, conv, state="running", max=int(st["round"]) + ROUNDS, note="")
        _make(session, conv)
    elif action == "switch":   # 换人来查: `text` names the agent, else the next one that can
        _switch(session, conv, text.strip())
    else:
        raise DomainError(f"不认识的操作：{action}", code="bad_action")


def _switch(session: Session, conv: Conversation, wanted: str) -> None:
    from app.services import conversations as conv_svc

    st = state(conv)
    maker = session.get(AgentInstance, st["maker"])
    new = session.get(AgentInstance, wanted) if wanted else conv_svc.pick_agent(
        session, conv.project_id, "review", exclude={st["maker"], st["checker"]},
        exclude_provider=maker.provider_id if maker else None)
    if new is None or not new.enabled or new.id in (st["maker"], st["checker"]):
        raise DomainError("没有别的 Agent 可以来查（都停用了或不健康）。", code="no_reviewer")
    conv.reviewer_agent_id = new.id
    checking = st["state"] == "running" and st["steps"][-1]["kind"] == "check"
    _save(session, conv, checker=new.id, state="running", note="", max=max(int(st["max"]), int(st["round"]) + 1))
    if not checking:
        if st["state"] == "need_owner":
            _check(session, conv)
        return   # the maker is at work: the new one checks when it is done
    _end_step(session, conv, "stopped", "换人了")
    for m in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.status.in_(("pending", "running")),
            ConversationMessage.data[KEY].astext == CHECK).with_for_update()):
        m.data = {**{k: v for k, v in (m.data or {}).items() if k != KEY}, "stop": True}
        if m.status == "pending":
            m.status, m.text = "skipped", "换人来查了。"
    _check(session, conv)
