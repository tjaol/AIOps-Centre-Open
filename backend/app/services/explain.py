"""Why a task stopped and what to do next, in plain Chinese (ADR-179).

The owner (2026-12-11), on task #21's card: "为什么做不下去？看不到原因，以后每次要写明中文注释，什么原因怎么修改？"
The card showed only the reviewer's English sentence and a retrospective that said "目标达成". From now on every
task that stops (blocked, failed, cancelled) gets three things on its card:

- ``cause``: what happened, in words a person understands without the logs;
- ``fix``: the concrete next step;
- ``actions``: the buttons that do it (retry, continue with extra conditions, clone, cancel, open a page).

The text is built from what the platform recorded (failure kind, state reason, the last review, the arbiter's
decision), not by asking a model, so it is there at once, costs nothing and works offline. The agent's own
words are kept as ``original``; when they are in English the card shows them folded, under the Chinese.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Approval, Project, Review, Task, TaskEvent

ROLE_ZH = {"developer": "开发", "fixer": "修复", "tester": "测试", "reviewer": "评审", "challenger": "反方评审",
           "planner": "拆解", "arbiter": "仲裁", "develop": "开发", "review": "评审", "plan": "拆解"}

# English phrases reviewers and agents often use when they stop, and what they mean for the owner.
HINTS: list[tuple[str, str]] = [
    (r"diff (is|was) empty|empty diff|no (code )?changes|made no changes|nothing changed",
     "这一轮没有任何代码改动，评审没有东西可看"),
    (r"\bWSL\b|target (wsl )?environment|on the owner'?s machine",
     "验收标准要求在你电脑的目标环境（如 WSL）里真实跑通，评审拿不到这样的证据"),
    (r"could not (verify|run|confirm|execute)|cannot (run|verify|execute)|unable to (run|verify)",
     "评审只能读代码、不能运行，没法亲自确认验收标准"),
    (r"product decision|owner (must|needs to|should) (decide|choose)|needs? (a |the )?(human|owner)",
     "需要你做一个产品上的决定，Agent 不能替你定"),
    (r"credential|api key|\btoken\b|secret|password|\blog ?in\b",
     "需要你的账号、密钥或登录"),
    (r"network|offline|internet|download",
     "需要联网，而 Agent 的运行环境不能联网"),
    (r"out of scope|scope", "要求超出了这个任务的范围"),
    (r"timed? ?out|timeout", "运行超时"),
]


def is_english(text: str) -> bool:
    """Mostly Latin letters and hardly any Chinese: shown folded as "原文（英文）" under the Chinese."""
    letters = sum(ch.isascii() and ch.isalpha() for ch in text)
    cjk = sum("一" <= ch <= "鿿" for ch in text)
    return letters >= 20 and cjk * 4 < letters / 4


def hints(text: str) -> list[str]:
    found: list[str] = []
    for pattern, meaning in HINTS:
        if re.search(pattern, text, re.IGNORECASE) and meaning not in found:
            found.append(meaning)
    return found


def _said(text: str) -> str:
    """The gist of an agent's sentence for the Chinese cause: its own words when Chinese, else the hints."""
    text = (text or "").strip()
    if not text:
        return ""
    if not is_english(text):
        return text[:300]
    return "；".join(hints(text))


def _conflict_files(reason: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"Merge conflict in (\S+)", reason)))[:5]


def _last_review(s: Session, task_id: int) -> Review | None:
    return s.scalar(select(Review).where(Review.task_id == task_id).order_by(Review.id.desc()).limit(1))


def _events(s: Session, task_id: int, *types: str) -> list[TaskEvent]:
    return list(s.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.event_type.in_(types))
                          .order_by(TaskEvent.id)))


def arbiter_note(s: Session, task: Task) -> dict[str, Any] | None:
    """The arbiter's last decision, when it came after the last review: it overrides that review's verdict."""
    found = _events(s, task.id, "approval.arbitrated")
    if not found:
        return None
    ev = found[-1]
    review = _last_review(s, task.id)
    if review is not None and review.created_at and ev.created_at and ev.created_at < review.created_at:
        return None
    summary = str((ev.payload or {}).get("summary") or "")
    accept = (ev.payload or {}).get("decision") == "accept"
    return {"decision": "pass" if accept else "rework",
            "label": "仲裁裁定：可以交付" if accept else "仲裁裁定：还要再改",
            "said": "" if is_english(summary) else summary[:300],
            "original": summary[:3000], "original_is_english": is_english(summary)}


def explain(s: Session, task: Task) -> dict[str, Any] | None:
    """The card's "为什么停下 / 怎么修改" for a task that stopped; None while it runs or after a clean finish."""
    out: dict[str, Any] | None
    if task.state in ("blocked", "failed"):
        out = _stopped(s, task)
    elif task.state == "cancelled":
        out = _cancelled(s, task)
    else:
        out = None
    arb = arbiter_note(s, task)
    if out is None:
        return {"state": task.state, "kind": "", "headline": "", "cause": "", "fix": "", "actions": [],
                "original": "", "original_is_english": False, "arbiter": arb} if arb else None
    original = out.pop("original", None)
    if original is None:
        original = task.state_reason or ""
    out.update({"state": task.state, "original": original[:3000], "original_is_english": is_english(original),
                "arbiter": arb})
    if task.metadata_json.get("owner_conditions"):
        out["conditions"] = [c.get("text", "") for c in task.metadata_json["owner_conditions"]][-5:]
    return out


def _card(kind: str, headline: str, cause: str, fix: str, actions: list[str], **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "headline": headline, "cause": cause, "fix": fix, "actions": actions, **extra}


def _failover_mode(s: Session) -> str:
    from app.services.waiting import failover_mode

    return failover_mode(s)


def _stopped(s: Session, task: Task) -> dict[str, Any]:
    meta = task.metadata_json or {}
    kind = str(meta.get("last_failure_kind") or "")
    reason = task.state_reason or ""
    project = s.get(Project, task.project_id)
    branch = project.default_branch if project else "main"

    if reason.startswith("provider_limit"):
        wait = (meta.get("limit_wait") or {}).get("minutes")
        return _card("provider_limit", "Agent 额度用完，等会儿自动继续",
                     "Agent 所用的账号报告额度或频率用完了，不是任务本身的问题。"
                     + (f"平台会在 {wait} 分钟后自动再试。" if wait else "平台会稍后自动再试。"),
                     "不用管，到时间会自己继续。"
                     + ("设置里“额度满时”选了停下等额度，所以没有换 Agent；要自动换，改成“换任何有额度的 Agent”。"
                        if _failover_mode(s) == "off" else
                        "现在没有别的 Agent 能接手（都停用、都到上限，或评审要换另一家时没人可换）；"
                        "启用一个有额度的 Agent 后点“重试”，平台会交给它接着做。"),
                     ["retry", "agents"])
    if kind == "max_cycles" and "reviewer reported blocked" in reason:
        review = _last_review(s, task.id)
        said = _said(review.summary if review else "")
        pending = s.scalar(select(Approval).where(Approval.task_id == task.id, Approval.category == "escalation",
                                                  Approval.status == "pending").limit(1))
        delegated = pending is not None and bool(_events(s, task.id, "approval.delegated"))
        fix = ("仲裁 Agent 正在裁决，几分钟内会自动继续，不用管。" if delegated else
               "看下面评审的理由：如果它要的东西做不到或不需要（比如要在你电脑的 WSL 里跑完整 CI 才算数），"
               "点“加条件继续做”，写明可以怎么验收或可以跳过什么，开发和评审都会照这个条件再做一轮；"
               "如果只是要再多给几轮，点“重试”；不需要这个任务了就“取消”。")
        return _card("reviewer_blocked", "评审认为按现在的要求做不下去",
                     "评审 Agent 判定“做不下去”（不是“要修改”），所以没有再返工，停下来等你决定。"
                     + (f"它的理由：{said}。" if said else ""),
                     fix, ["continue", "retry", "cancel"],
                     original=review.summary if review else reason)
    if kind == "max_cycles":
        review = _last_review(s, task.id)
        said = _said(review.summary if review else "")
        return _card("max_cycles", "评审轮数用完，还没通过",
                     f"开发和评审来回了 {task.review_cycle} 轮，评审还在要求修改，达到了这个任务允许的轮数上限。"
                     + (f"最后一轮评审说：{said}。" if said else ""),
                     "点“重试”再给几轮；如果评审一直在挑同一类问题，点“加条件继续做”写明哪些可以不改、做到什么程度就算完成。",
                     ["retry", "continue", "cancel"], original=review.summary if review else reason)
    if kind == "no_change":
        nothing = _events(s, task.id, "task.nothing_to_deliver")
        detail = str(((nothing[-1].payload if nothing else {}) or {}).get("why") or "")
        return _card("no_change", "这一轮没有改出东西，没有可交付的",
                     "开发 Agent 这一轮没有带来任何新改动" + (f"（{detail}）" if detail else "")
                     + "，所以不评审、不合并。常见原因：问题已经被别的任务修好了，或者任务说明不够具体。",
                     f"已经不需要就点“取消”。还要改的话点“加条件继续做”，写清楚具体要改什么，"
                     f"会从最新的 {branch} 重做一轮。",
                     ["continue", "cancel", "retry"])
    if kind == "machine_unreachable":   # ADR-204
        return _card("machine_unreachable", "没能在目标机器上运行",
                     "这个任务要在你的算力机器上跑，但没有一台机器真正执行过命令。"
                     + (reason.split("。")[0].replace("没能在机器上运行", "原因") + "。" if reason else "")
                     + "常见原因：机器关机或 Tailscale 没连上、小代理没在跑、一直是别人的预约时间。",
                     "到“算力”页确认机器在线（点「检查」），然后点“重试”：只重跑机器这一步，不重新开发。"
                     "不需要在机器上跑了，就在任务页的「在机器上运行」里关掉，再点“重试”。",
                     ["retry", "machines", "cancel"])
    if kind == "merge_conflict":
        files = _conflict_files(reason)
        return _card("merge_conflict", f"合并进 {branch} 时有冲突",
                     f"这个任务改的文件，在它开发期间被别的任务也改了并先合进了 {branch}"
                     + (f"（冲突的文件：{'、'.join(files)}）" if files else "") + "，两边的改动没法自动合在一起。"
                     + (f"平台已经自动从最新代码重做过 {meta['merge_auto_reworks']} 次，还是合不进去。"
                        if meta.get("merge_auto_reworks") else ""),
                     f"点“重试”：开发 Agent 会从最新的 {branch} 重新做一轮，把冲突处理掉。"
                     "如果别的任务已经做了同样的事，直接“取消”。",
                     ["retry", "cancel", "continue"])
    if kind == "merge_tests_failed":
        return _card("merge_tests_failed", f"和最新的 {branch} 合在一起后测试没过",
                     f"这个任务单独测试是绿的，但 {branch} 在这期间有了别的改动，"
                     "两者合在一起后测试失败，所以没有合并。",
                     f"点“重试”：会从最新的 {branch} 重新做一轮。", ["retry", "continue", "cancel"])
    if kind == "local_ci_failed" and "AIOPS-CI: windows=failed" in str(meta.get("local_ci_log") or ""):
        return _card("local_ci_failed", "在你电脑的 Windows 上实机验收没通过",
                     "Linux 里的测试和冒烟都过了，但项目自带的 scripts/smoke-windows.ps1 在你电脑的 Windows "
                     "PowerShell 里（干净副本、普通用户、没有终端输入）失败了，所以没有合并。"
                     "这类问题只在 Windows 上出现，比如 PowerShell 5.1 的语法、引号、路径或编码。",
                     "点“重试”：开发 Agent 会带着 Windows 的输出返工一轮。"
                     "如果这个检查本身不需要，点“加条件继续做”说明。",
                     ["retry", "continue", "cancel"], original=str(meta.get("local_ci_log") or reason)[-1500:])
    if kind == "local_ci_failed":
        return _card("local_ci_failed", "你电脑上的本机 CI 没通过",
                     "这个提交在你电脑的本机 CI（干净检出、普通用户运行 scripts/ci.sh）里失败了，所以没有合并。"
                     "这是代码或脚本的问题，日志在“看过程明细”里。",
                     "点“重试”：开发 Agent 会带着 CI 日志返工一轮。如果失败的是不需要的检查，点“加条件继续做”说明。",
                     ["retry", "continue", "cancel"], original=str(meta.get("local_ci_log") or reason)[-1500:])
    if kind == "local_ci_error":
        return _card("local_ci_error", "本机 CI 环境出错（不是代码问题）",
                     "你电脑上的本机 CI 没能正常跑完：机器、WSL 或 Docker 出了问题，代码本身还没被检查。",
                     "确认本机 CI 在运行（双击“本机CI.cmd”）、WSL 和 Docker Desktop 正常，"
                     "然后点“重试”，会用同一个提交再跑一次。",
                     ["retry", "cancel"], original=str(meta.get("local_ci_log") or reason)[-1500:])
    if kind == "delivery_failed":
        return _card("delivery_failed", "已经批准，但推送或建 PR 失败",
                     "改动已经评审和批准，平台在推送到仓库或创建 PR 时出错（多半是 GitHub 连接、权限或网络）。",
                     "检查设置里的 GitHub 连接后点“重试”，只会重做交付这一步，不用重新开发。", ["retry", "cancel"])
    if kind == "usage_limit" or reason.startswith("usage_limit"):
        if reason.startswith("usage_limit: incubator total"):
            nums = re.search(r"used ([\d,]+) tokens in the last 24h \(cap ([\d,]+), (\d+)%", reason)
            return _card("usage_limit", "孵化总额度到上限，晚点自动继续",
                         "所有孵化项目最近 24 小时一共用掉的 token 到了孵化总额度"
                         + (f"（已用 {nums.group(1)}，上限 {nums.group(2)}，平台额度的 {nums.group(3)}%）"
                            if nums else "")
                         + "。孵化给主平台让路，这个任务先不开始。",
                         "不用做什么：24 小时内的用量回落后平台自动继续。想马上继续，就在设置里调高 "
                         "incubator_quota_share 或 incubator_daily_token_cap。", ["incubator", "cancel"])
        if "incubat" in reason:
            used = re.search(r"used ([\d,]+) tokens \(its incubation budget ([\d,]+)\)", reason)
            cause, fix, acts = ("这个孵化项目用掉的 token 超过了它的孵化预算"
                                + (f"（已用 {used.group(1)}，预算 {used.group(2)}）" if used else "")
                                + "。预算不会自己恢复，平台不会自动重试。",
                                "点“加预算重试”提高这个项目的预算，任务马上继续（也可以到“孵化”页调）；不想再花就“取消”。",
                                ["incubator", "retry", "cancel", "raise_budget"])
            from app.services import budget_retry

            return _card("usage_limit", "孵化项目的预算用完了", cause, fix, acts, budget=budget_retry.offer(s, task))
        elif "budget" in reason:
            cause, fix, acts = ("这个任务累计用量超过了它的预算。",
                                "在任务设置里提高预算（或在设置页提高默认预算），再点“重试”。", ["retry", "cancel"])
        else:
            cause, fix, acts = ("Agent 账号最近 24 小时的用量到了你设置的上限。",
                                "没有别的有额度的 Agent 能接手。等用量回落会自己继续；也可以在“设置”里调高上限，"
                                "或启用一个有额度的 Agent，再点“重试”。", ["retry", "agents", "cancel"])
        return _card("usage_limit", "用量到上限，没有开始", cause, fix, acts)
    if "reviewer unavailable" in reason or "no developer available" in reason or "no planner available" in reason:
        who = "评审" if "reviewer" in reason else "拆解" if "planner" in reason else "开发"
        return _card("no_agent", f"没有可用的{who} Agent",
                     f"现在没有能接这个任务的{who} Agent（评审必须和开发是不同的 Agent）。",
                     "到“Agent 中心”至少启用两个不同的 Agent，再点“重试”。", ["agents", "retry", "cancel"])
    if kind in ("develop", "review", "plan") or task.state == "failed":
        role = ROLE_ZH.get(kind, "Agent")
        err = reason.split(": ", 1)[-1] if ": " in reason else reason
        from app.services.waiting import was_model_refused

        if was_model_refused(err):   # ADR-263
            named = re.search(r"((?:Fable|Opus|Sonnet|Haiku|gpt-)[\w.]*(?: \d[\d.]*)?)", err)
            return _card("model_refused", "这个账号用不了选的模型",
                         f"{role} Agent 的账号套餐里没有这个模型" + (f"（{named.group(1)}）" if named else "")
                         + "，或者要另外付费才能用。这不是任务本身的问题。",
                         "点“重试”：平台已经记下这个账号用不了哪些模型，会换一个它能用的。还不行就到“Agent 中心”"
                         "给它选别的模型，或换一个 Agent。",
                         ["retry", "agents", "cancel"])
        said = _said(err)
        if re.search(r"invalid verdict|no structured verdict|valid JSON|not a JSON", err, re.IGNORECASE):
            said = "Agent 回答的格式不对，平台读不懂它的结论"
        elif re.search(r"unauthori[sz]ed|401|403|login|expired", err, re.IGNORECASE):
            said = "Agent 的账号登录失效了"
        return _card(kind or "failed", f"{role} Agent 运行出错",
                     f"{role} Agent 这一步没跑完" + (f"：{said}" if said else "") + "。这是运行出错，不是评审不通过。",
                     "点“重试”。同样的错误第二次出现时，到“Agent 中心”换一个 Agent 再试，或检查它的登录。",
                     ["retry", "agents", "cancel"])
    return _card(kind or "stopped", "任务停下了",
                 f"任务停在“{task.state}”状态" + (f"：{_said(reason) or reason[:200]}" if reason else "") + "。",
                 "点“重试”；如果还是一样，点“加条件继续做”写明要怎么处理，或取消。", ["retry", "continue", "cancel"])


def _cancelled(s: Session, task: Task) -> dict[str, Any]:
    reason = task.state_reason or ""
    if reason.startswith("自动清理"):
        # ADR-180: the periodic sweep found the problem gone; the reason already says which fact showed it.
        return _card("stale_cleared", "已自动清理：问题已经不存在了",
                     reason.removeprefix("自动清理：") + "。平台定时复查卡住和失败的任务，问题消失的就自动取消，"
                     "不再挂在“需要注意”里。",
                     "不用做什么。如果你认为还有要做的，点“加条件重新做”，写清楚还差什么。", ["clone"])
    if "没有可交付的改动" in reason or "不用修了" in reason:
        green = "CI" in reason or (task.metadata_json or {}).get("kind") == "ci_fix"
        return _card("nothing_to_deliver", "已取消：没有需要交付的改动",
                     "这个任务最后没有带来任何新改动。"
                     + ("它要修的 CI 已经被别的任务修好了（已经是绿的），不用再修。" if green else
                        "它要做的事，默认分支里已经有了（多半是别的任务做过了）。"),
                     "不用做什么。如果你认为还有要改的地方，点“加条件重新做”，写清楚还差什么。", ["clone"])
    if reason.startswith("approval rejected"):
        why = reason.split(":", 1)[-1].strip()
        return _card("rejected", "审批时被拒绝，已取消",
                     "审批时选择了拒绝" + (f"，理由：{why}" if why else "") + "。",
                     "要换个做法就点“加条件重新做”，写明要求。", ["clone"])
    if reason in ("", "cancelled by user") or reason.startswith("cancelled by"):
        return _card("cancelled_by_user", "已手动取消", "这个任务是手动取消的。",
                     "需要的话点“加条件重新做”。", ["clone"])
    return _card("cancelled", "已取消", f"取消原因：{_said(reason) or reason[:200]}。",
                 "需要的话点“加条件重新做”。", ["clone"])

