"""ADR-250: how fast or how carefully a question is answered: which model, how much thinking, by kind of question.

The owner asks something in the browser extension and waits in front of it, so the fast model is the default and
the strong one is for questions that need thinking. The kind is read off the words, in the same moment the question
arrives: asking a model first would be one more wait.

  kind     what                               model level (account_models)      effort
  quick    summary, translation, what is it   2 (Sonnet / Terra)               low
  search   look something up                  2, and it may search the web      low
  think    why, compare, worth it, a plan     3 (Opus / Sol)                    low, medium with more than one sign
  deep     the owner says: think hard         3                                 high

A brainstorm turn stays on level 2 (several of them run one after another) and its summary is on level 3.
`want` is the owner's own choice in the panel and wins: "fast" (level 2, low) or "deep" (level 3, high).

It is used by conversations whose `options.speed` is set (the extension sets it: auto / fast / deep). There it
comes before the model on the agent's Settings row (ADR-200), which is meant for work on tasks; a model picked for
that one chat under its input box (ADR-223) comes before both. Levels the owner changed on the Agents page count
here too, and a model with level 0 is never used.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AgentInstance, Conversation, ConversationMessage
from app.services import account_models, agent_models, model_auto, runtime_settings

WANTS = ("auto", "fast", "deep")
FAST, STRONG = 2, 3
LONG = 300        # a question of this many characters is not a quick one

_DEEP = ("深入", "仔细想", "认真想", "好好想", "想清楚", "全面分析", "系统分析", "深度分析", "深度思考", "推演",
         "think hard", "think carefully", "in depth", "in-depth", "thorough")
_THINK = (
    "为什么", "为啥", "分析", "对比", "比较一下", "比较下", "哪个好", "哪个更", "区别", "优缺点", "利弊", "方案",
    "设计", "架构", "怎么实现", "如何实现", "怎么做", "怎么改", "值得", "值不值", "靠谱", "坑", "风险", "可行",
    "评估", "建议", "策略", "规划", "计划", "点子", "启发", "有什么用", "用在我", "能不能用", "优化", "推理",
    "证明", "该不该", "要不要", "应该",
    "why", "analy", "compar", "versus", "vs ", "trade-off", "tradeoff", "pros and cons", "design", "architect",
    "strateg", "plan to", "plan for", "a plan", "should", "worth", "feasib", "risk", "pitfall", "idea", "evaluat",
    "recommend", "how useful", "how is this useful", "is this solid")
_SEARCH = (
    "搜", "查一下", "查查", "查下", "查找", "查询", "帮我查", "帮我找", "找一下", "找找", "最新", "价格", "多少钱",
    "官网", "哪里买", "哪里下载", "下载地址", "有没有类似", "类似的", "同类", "新闻",
    "search", "look up", "find me", "latest", "price", "how much", "in the news", "official site", "similar to")
_GO_ON = re.compile(r"^(继续|接着|详细|展开|再说|再多说|然后呢|还有吗|还有呢|go on|continue|more|tell me more)", re.I)
_LINK = re.compile(r"https?://\S+")


def _found(text: str, words: tuple[str, ...]) -> list[str]:
    """The words of the list that are in the text; an English one only from the start of a word."""
    return [w for w in words if (re.search(rf"\b{re.escape(w)}", text) if w.isascii() else w in text)]


def classify(text: str, before: str = "") -> dict[str, Any]:
    """{"kind", "word" (what it was read off, "" = nothing special), "signs", "web"}. `before` is the kind of the
    question before this one: "继续" is as hard as what it goes on with."""
    words = _LINK.sub("", text or "").strip().lower()
    if before and len(words) <= 20 and _GO_ON.match(words):
        return {"kind": before, "word": "", "signs": 1, "web": before == "search"}
    deep, think, search = _found(words, _DEEP), _found(words, _THINK), _found(words, _SEARCH)
    web = bool(search)
    if deep:
        return {"kind": "deep", "word": deep[0], "signs": len(deep) + len(think), "web": web}
    if think:
        return {"kind": "think", "word": think[0], "signs": len(think) + (len(words) > LONG), "web": web}
    if search:
        return {"kind": "search", "word": search[0], "signs": len(search), "web": True}
    if len(words) > LONG:
        return {"kind": "think", "word": "", "signs": 1, "web": False}
    return {"kind": "quick", "word": "", "signs": 0, "web": False}


def _spec(asked: dict[str, Any], want: str, turn: str) -> tuple[int, str]:
    """(model level, effort)."""
    if want == "fast":
        return FAST, "low"
    if want == "deep" or asked["kind"] == "deep":
        return (FAST, "medium") if turn == "opinion" and want != "deep" else (STRONG, "high")
    if turn == "summary":
        return STRONG, "low"
    if asked["kind"] == "think":
        if turn == "opinion":
            return FAST, "low"
        return STRONG, "medium" if asked["signs"] > 1 else "low"
    return FAST, "low"


def _effort(supported: list[str], want: str) -> str:
    """`want`, or the nearest lower one the model has, else its lowest."""
    usable = [e for e in model_auto.EFFORTS if e in supported]
    lower = [e for e in usable if model_auto.EFFORTS.index(e) <= model_auto.EFFORTS.index(want)]
    return lower[-1] if lower else usable[0] if usable else ""


def route(session: Session, agent: AgentInstance, text: str, *, want: str = "auto", turn: str = "",
          before: str = "") -> dict[str, Any]:
    """What answers this: {"kind", "word", "want", "web", "agent_id", "model", "effort"}; an empty model is the
    agent's own default (a provider with no list of models). `turn`: "" a chat answer, "opinion" or "summary" of a
    brainstorm."""
    asked = classify(text, before)
    kind = {"fast": "quick", "deep": "deep"}.get(want, asked["kind"])   # what it is answered as
    out: dict[str, Any] = {"kind": kind, "word": asked["word"], "want": want, "web": asked["web"],
                           "agent_id": agent.id, "model": "", "effort": ""}
    if agent.provider_id not in agent_models.PROVIDERS:
        return out
    level, effort = _spec(asked, want, turn)
    listed = account_models.view(agent, runtime_settings.get(session, "model_auto_model_levels"))["models"]
    levels = model_auto._by_level(listed)
    if not levels:
        return out
    model = levels[model_auto._nearest(levels, level)]
    supported = model["efforts"] or agent_models.CATALOG[agent.provider_id]["efforts"]
    return {**out, "model": str(model["value"]), "effort": _effort(supported, effort)}


def for_message(session: Session, conv: Conversation, msg: ConversationMessage,
                agent: AgentInstance) -> dict[str, Any] | None:
    """The route of one waiting answer, or None when this conversation does not use them."""
    want = str((msg.data or {}).get("speed") or (conv.options or {}).get("speed") or "")
    if want not in WANTS or msg.role == "reviewer":
        return None
    said = list(session.scalars(select(ConversationMessage).where(
        ConversationMessage.conversation_id == conv.id, ConversationMessage.author == "owner",
        ConversationMessage.id < msg.id).order_by(ConversationMessage.id.desc()).limit(5)))
    if not said:
        return None
    before = ""
    for earlier in reversed(said[1:]):
        before = classify(earlier.text, before)["kind"]
    turn = {"opinion": "opinion", "summary": "summary"}.get(msg.kind, "") if conv.kind == "brainstorm" else ""
    # a follow-up in a discussion is short: how hard it is, is what the whole discussion is about
    text = "\n".join(m.text for m in said) if turn else said[0].text
    return route(session, agent, text, want=want, turn=turn, before=before)


def plan(session: Session, conv: Conversation) -> None:
    """Put the route on every answer that is waiting, so the panel shows it before a worker starts."""
    for msg in session.scalars(select(ConversationMessage).where(
            ConversationMessage.conversation_id == conv.id, ConversationMessage.status == "pending")):
        agent = session.get(AgentInstance, msg.agent_id) if msg.agent_id else None
        if agent is not None and (found := for_message(session, conv, msg, agent)) is not None:
            msg.data = {**(msg.data or {}), "route": found}
    session.flush()


def label(model: str) -> str:
    """A model as people say it: claude-sonnet-5-6 -> Sonnet 5.6, gpt-6.2-sol -> GPT-6.2 Sol, opus -> Opus."""
    m = re.sub(r"-\d{8}$", "", (model or "").strip())
    if found := re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?(\[1m\])?", m):
        name, major, minor, big = found.groups()
        return f"{name.capitalize()} {major}{f'.{minor}' if minor else ''}{big or ''}"
    if found := re.fullmatch(r"gpt-([\d.]+)(?:-([a-z]+))?", m):
        return f"GPT-{found[1]}" + (f" {found[2].capitalize()}" if found[2] else "")
    return m[:1].upper() + m[1:]
