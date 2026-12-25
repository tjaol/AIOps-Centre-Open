#!/usr/bin/env python3
"""整理工作痛点（ADR-152）：只在你自己的电脑上运行。

读你本机 Codex / Claude Code 的对话记录里【你自己说的话】（最近 N 天），在本机整理成一份
“工作流程痛点”草稿：反复出现的事、你嫌麻烦 / 想改进的话。不联网、不调用任何 AI，原文不离开这台电脑。

草稿用记事本打开给你看、可以随便改；你关掉记事本后回答 Y，才把草稿写进面板“孵化 → 点子池 →
我的工作背景”（只替换其中“来自本地对话”那一段，你自己写的部分不动）。每晚的点子轮会参考它。

    双击 整理工作痛点.cmd          或   python scripts/work-brief.py [--days 14] [--no-save]
    python scripts/work-brief.py --self-test

读哪些文件（存在才读）：
    Claude Code：~/.claude/projects/*/*.jsonl         （只读 type=user 的文字，不读工具结果）
    Codex：      ~/.codex/history.jsonl，没有时读 ~/.codex/sessions/**/rollout-*.jsonl
Claude 桌面 App / 网页版的聊天不在本机文件里，读不到。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

MARK_START = "<!-- 来自本地对话（整理工作痛点.cmd 生成，你确认过） -->"
MARK_END = "<!-- 本地对话整理结束 -->"
MAX_QUOTE = 140
MAX_QUOTES = 25
BRIEF_LIMIT = 7500

# 嫌麻烦、出错、想改进的说法（中英）。命中越多越靠前。
PAIN = ["又", "总是", "每次", "还是", "老是", "麻烦", "繁琐", "手动", "重复", "忘", "漏", "慢", "卡", "错",
        "失败", "不行", "没用", "报错", "问题", "能不能", "可不可以", "为什么", "怎么又", "太多", "浪费", "烦",
        "again", "always", "every time", "manually", "forgot", "slow", "stuck", "broken", "fails", "error",
        "why", "annoying", "tedious", "waste"]
# 常见的事（按出现次数排“反复出现的事”）。
TOPICS = {"周报 / 汇报": ["周报", "日报", "汇报", "报告", "report"], "会议 / 纪要": ["会议", "纪要", "meeting"],
          "邮件 / 沟通": ["邮件", "email", "回复", "通知"], "表格 / 数据": ["excel", "表格", "数据", "csv", "统计"],
          "审批 / 流程": ["审批", "流程", "签字", "approve"], "代码 / 测试": ["测试", "test", "bug", "报错", "部署", "deploy"],
          "Agent / 平台": ["agent", "平台", "claude", "codex", "任务", "pr"], "截止 / 时间": ["截止", "deadline", "周五", "明天", "延期"],
          "文档 / 资料": ["文档", "资料", "ppt", "word", "pdf", "handoff"], "手机 / 远程": ["手机", "远程", "iphone"]}

SECRET = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[邮箱]"),
    (re.compile(r"https?://\S+"), "[链接]"),
    (re.compile(r"\b(?:sk|ghp|gho|xox[abp]|AKIA)[-_A-Za-z0-9]{10,}\b"), "[密钥]"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "[长串]"),
    (re.compile(r"\b\d{11,}\b"), "[号码]"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+"), r"C:\\Users\\…"),
    (re.compile(r"/(?:Users|home)/[^/\s]+"), "/~"),
]


def redact(text: str) -> str:
    for rx, repl in SECRET:
        text = rx.sub(repl, text)
    return text


def _skip(text: str) -> bool:
    t = text.strip()
    return (not t or t.startswith(("<", "Caveat:", "[Request interrupted", "This session is being continued"))
            or len(t) < 4)


def _ts(value: object) -> datetime | None:
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value / (1000 if value > 1e12 else 1), tz=UTC)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _lines(path: Path):
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def claude_messages(root: Path, since: datetime) -> list[tuple[datetime, str, str]]:
    out = []
    for path in sorted((root / "projects").glob("*/*.jsonl")):
        if datetime.fromtimestamp(path.stat().st_mtime, tz=UTC) < since:
            continue
        project = path.parent.name.split("-")[-1] or path.parent.name
        for rec in _lines(path):
            if not isinstance(rec, dict) or rec.get("type") != "user" or rec.get("isMeta"):
                continue
            at = _ts(rec.get("timestamp"))
            if at is None or at < since:
                continue
            content = (rec.get("message") or {}).get("content")
            texts = [content] if isinstance(content, str) else [
                c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
            out += [(at, f"Claude · {project}", t) for t in texts if isinstance(t, str) and not _skip(t)]
    return out


def codex_messages(root: Path, since: datetime) -> list[tuple[datetime, str, str]]:
    out = []
    history = root / "history.jsonl"
    if history.exists():
        for rec in _lines(history):
            at = _ts(rec.get("ts")) if isinstance(rec, dict) else None
            text = rec.get("text") if isinstance(rec, dict) else None
            if at and at >= since and isinstance(text, str) and not _skip(text):
                out.append((at, "Codex", text))
        return out
    for path in sorted((root / "sessions").glob("**/rollout-*.jsonl")):
        if datetime.fromtimestamp(path.stat().st_mtime, tz=UTC) < since:
            continue
        for rec in _lines(path):
            if not isinstance(rec, dict):
                continue
            item = rec.get("payload") if rec.get("type") == "response_item" else rec
            if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "user":
                continue
            at = _ts(rec.get("timestamp")) or datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            if at < since:
                continue
            for c in item.get("content") or []:
                text = c.get("text") if isinstance(c, dict) else None
                if isinstance(text, str) and not _skip(text):
                    out.append((at, "Codex", text))
    return out


def _quote(text: str) -> str:
    one = " ".join(redact(text).split())
    return one if len(one) <= MAX_QUOTE else one[:MAX_QUOTE] + "…"


def summarize(messages: list[tuple[datetime, str, str]], days: int, now: datetime | None = None) -> str:
    """A draft the owner reads and edits. Counts and short quotes only; nothing is sent anywhere."""
    now = now or datetime.now(UTC)
    if not messages:
        return (f"# 来自本地对话的工作痛点（最近 {days} 天）\n\n没有找到 Codex / Claude Code 的本地对话记录。\n")
    sources = Counter(src.split(" · ")[0] for _, src, _ in messages)
    days_active = len({at.date() for at, _, _ in messages})
    topics = Counter()
    for _, _, text in messages:
        low = text.lower()
        for name, words in TOPICS.items():
            if any(w in low for w in words):
                topics[name] += 1
    scored: list[tuple[int, datetime, str, str]] = []
    seen: set[str] = set()
    for at, src, text in messages:
        low = text.lower()
        hits = sum(1 for w in PAIN if w in low)
        q = _quote(text)
        key = q[:40]
        if hits and key not in seen:
            seen.add(key)
            scored.append((hits, at, src, q))
    scored.sort(key=lambda x: (-x[0], -x[1].timestamp()))
    lines = [f"# 来自本地对话的工作痛点（最近 {days} 天，{now.date().isoformat()} 整理）", "",
             f"你说了 {len(messages)} 段话，{days_active} 天里用过："
             + "、".join(f"{k} {v} 段" for k, v in sources.most_common()) + "。", "",
             "## 反复出现的事", ""]
    lines += [f"- {name}：{n} 次" for name, n in topics.most_common(8)] or ["- （没看出明显的主题）"]
    lines += ["", "## 你嫌麻烦或想改进的话（原话节选，已去掉链接、邮箱、长串）", ""]
    lines += [f"- [{at.date().isoformat()} {src}] {q}" for _, at, src, q in scored[:MAX_QUOTES]] or ["- （没有）"]
    lines += ["", "## 你自己补一句（可选）", "", "- 最想先解决的是：", ""]
    return "\n".join(lines)


def merge_brief(current: str, draft: str) -> str:
    """Replace the local-conversation section of the brief, keep what the owner wrote himself."""
    if MARK_START in current and MARK_END in current:
        head, rest = current.split(MARK_START, 1)
        tail = rest.split(MARK_END, 1)[1]
        current = (head.rstrip() + "\n" + tail.lstrip()).strip()
    room = BRIEF_LIMIT - len(current) - len(MARK_START) - len(MARK_END) - 4
    block = draft.strip()[:max(0, room)]
    return (current + "\n\n" if current else "") + f"{MARK_START}\n{block}\n{MARK_END}"


# --------------------------------------------------------------------------- talking to the panel


def _env(name: str) -> str:
    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.exists():
        return ""
    for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _api(method: str, path: str, body: dict | None = None) -> dict:
    base = f"http://127.0.0.1:{_env('WEB_PORT') or '8080'}/api/v1"
    req = urllib.request.Request(base + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {_env('ADMIN_TOKEN')}",
                                          "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the local panel, never a proxy
    with opener.open(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _open_for_review(path: Path) -> None:
    if os.name == "nt":
        subprocess.run(["notepad.exe", str(path)], check=False)   # waits until Notepad is closed
    elif sys.platform == "darwin":
        subprocess.run(["open", "-W", "-e", str(path)], check=False)
    else:
        input(f"草稿在 {path}，看完 / 改完后按回车继续…")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--no-save", action="store_true", help="只生成草稿，不问要不要写进面板")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return _self_test()
    since = datetime.now(UTC) - timedelta(days=args.days)
    home = Path.home()
    messages = claude_messages(home / ".claude", since) + codex_messages(home / ".codex", since)
    draft = summarize(messages, args.days)
    out = Path(tempfile.gettempdir()) / "aiops-工作痛点草稿.md"
    out.write_text(draft, encoding="utf-8")
    print(f"找到你说的话 {len(messages)} 段。草稿：{out}")
    print("现在用记事本打开草稿：删掉不想给 Agent 看的、补上你想说的，保存后关掉记事本。")
    _open_for_review(out)
    if args.no_save:
        return 0
    answer = input("把这份草稿写进面板的“我的工作背景”？每晚的点子轮会参考它。(Y/n) ").strip().lower()
    if answer not in ("", "y", "yes"):
        print("没有写入。草稿留在上面的位置，随时可以删掉。")
        return 0
    try:
        current = _api("GET", "/incubator/brief").get("brief", "")
        _api("PUT", "/incubator/brief", {"brief": merge_brief(current, out.read_text(encoding="utf-8"))})
    except Exception as exc:  # noqa: BLE001
        print(f"写入面板失败（面板没开，或 .env 里的 ADMIN_TOKEN 不对）：{exc}")
        return 1
    print("已写入。在“孵化 → 点子池 → 我的工作背景”里可以看到和再改。")
    return 0


def _self_test() -> int:
    tmp = Path(tempfile.mkdtemp())
    now = datetime.now(UTC)
    old = (now - timedelta(days=40)).isoformat()
    (tmp / "claude" / "projects" / "C--work-report").mkdir(parents=True)
    (tmp / "claude" / "projects" / "C--work-report" / "s.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "timestamp": now.isoformat(), "message": {"content": "周报又把计划写成结果了，每次都要手动改"}},
        {"type": "user", "timestamp": now.isoformat(), "message": {"content": [
            {"type": "tool_result", "content": "secret output"}, {"type": "text", "text": "为什么测试总是失败？见 https://x.y/z?k=1"}]}},
        {"type": "user", "timestamp": now.isoformat(), "isMeta": True, "message": {"content": "meta"}},
        {"type": "user", "timestamp": now.isoformat(), "message": {"content": "<command-name>/clear</command-name>"}},
        {"type": "user", "timestamp": old, "message": {"content": "太老了，不该出现"}},
        {"type": "assistant", "timestamp": now.isoformat(), "message": {"content": "助手的话不读"}},
    ]), encoding="utf-8")
    (tmp / "codex").mkdir()
    (tmp / "codex" / "history.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"session_id": "a", "ts": int(now.timestamp()), "text": "会议纪要老是漏掉负责人，发给 boss@corp.com"},
        {"session_id": "a", "ts": int(now.timestamp()), "text": "token sk-abcdefghijklmnop1234 能不能别再出错"},
    ]), encoding="utf-8")
    since = now - timedelta(days=14)
    msgs = claude_messages(tmp / "claude", since) + codex_messages(tmp / "codex", since)
    assert len(msgs) == 4, msgs
    draft = summarize(msgs, 14, now)
    for must in ("周报又把计划写成结果", "为什么测试总是失败", "[链接]", "[邮箱]", "[密钥]", "周报 / 汇报", "会议 / 纪要"):
        assert must in draft, must
    for never in ("secret output", "meta", "太老了", "助手的话", "boss@corp.com", "sk-abcdefghijklmnop1234",
                  "/clear"):
        assert never not in draft, never
    brief = merge_brief("我自己写的背景", draft)
    assert brief.startswith("我自己写的背景") and MARK_START in brief
    again = merge_brief(brief, "# 新草稿")
    assert again.count(MARK_START) == 1 and "新草稿" in again and "周报又把计划" not in again
    assert again.startswith("我自己写的背景") and len(merge_brief("x" * 7000, draft)) <= BRIEF_LIMIT + 100
    assert "没有找到" in summarize([], 14, now)
    print("self-test ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
