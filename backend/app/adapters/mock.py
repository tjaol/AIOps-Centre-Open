"""Deterministic Mock agent (spec §8.4).

It simulates any provider in any role. As developer it writes real files into the
run's git worktree; as reviewer it inspects the real diff text it is given and returns
a structured verdict. Behaviour is controlled by `context["scenario"]`
(task.metadata_json["mock_scenario"]):

  reject_once (default)  first review requests changes (missing input validation), the fix passes
  pass                   first review passes
  always_reject          every review requests changes -> escalates after max cycles
  dev_crash              developer run raises (agent crash)
  dev_crash_once         first developer run of the task raises, later ones work (auto-retry, ADR-072)
  provider_limit_once    first developer run reports a usage limit, later ones work (ADR-077)
  dev_timeout            developer run hangs until the platform timeout fires
  break_tests            developer writes a failing test on cycle 1, fixes it on rework
  tool_approval          developer asks to run `pip install requests` (a tool approval in the inbox);
                         approved or denied, it records the decision and continues
  challenge_rejects_once like reject_once; with the pro/con review on (ADR-062) the challenger
                         objects once in its first round, then passes

Results produced by the Mock never prove that a real Claude/Codex integration works.
"""

import asyncio
import html
import json
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from app.adapters.base import AdapterError
from app.adapters.policy import person_only
from app.adapters.prompts import (
    CHAT_ROLE,
    CHAT_ROLES,
    CHAT_WORK_ROLE,
    parse_align,
    parse_answer,
    parse_chat_reply,
    parse_operator,
    parse_plan,
)

# ADR-222: how many chat turns each mock session has answered (adapters are made per run; sessions outlive them)
CHAT_TURNS: dict[str, int] = {}


def mock_proposal(title: str) -> dict[str, Any]:
    return {"understanding": f"做一个页面：{title}", "sample_markdown": "", "not_doing": ["不改别的页面"],
            "sketch_html": f"<main style='font:16px sans-serif;padding:16px'><h1>{html.escape(title)}</h1>"
                           "<p>草图：这里是一张表</p></main>",
            "questions": [{"question": "按周还是按月？", "options": ["按周", "按月"], "recommended": 0,
                           "irreversible": False},
                          {"question": "要不要能导出？", "options": ["先不做", "要"], "recommended": 0,
                           "irreversible": False}]}


def leave_preview(ws: Path, stem: str, title: str) -> None:
    folder = ws / "aiops-preview"
    folder.mkdir(exist_ok=True)
    (folder / f"{stem}.html").write_text(f"<main><h1>{html.escape(title)}</h1><p>{stem}</p></main>", encoding="utf-8")
    note = {"ready": ["页面骨架"], "doing": ["接上真实数据"], "differs": []} if stem == "first" else {}
    (folder / f"{stem}.json").write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")


class MockAgentAdapter:
    name = "mock"
    supports_chat = True

    def __init__(self, simulated_provider: str = "mock") -> None:
        self.simulated_provider = simulated_provider
        self._sessions: dict[str, dict[str, Any]] = {}

    async def check_health(self) -> dict[str, Any]:
        return {"status": "healthy", "detail": f"mock adapter simulating {self.simulated_provider}"}

    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str:
        resume = str(context.get("resume_session") or "") if role in CHAT_ROLES else ""
        if resume and context.get("scenario") == "resume_fail":
            raise AdapterError(f"No conversation found with session ID: {resume}")
        session_id = resume or f"mock-{self.simulated_provider}-{uuid.uuid4().hex[:12]}"
        self._sessions[session_id] = {
            "run_id": run_id, "session_id": session_id, "role": role, "workspace": workspace,
            "instructions": instructions, "context": context, "cancelled": False,
        }
        return session_id

    async def cancel_run(self, session_id: str) -> None:
        if session_id in self._sessions:
            self._sessions[session_id]["cancelled"] = True
            for fut in self._sessions[session_id].get("pending", {}).values():   # as the real adapters do
                if not fut.done():
                    fut.set_result({"approved": False, "reason": "run cancelled"})

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None:
        fut = self._sessions.get(session_id, {}).get("pending", {}).get(request_id)
        if fut is not None and not fut.done():
            fut.set_result(decision)

    def permission_pending(self, session_id: str, request_id: str) -> bool:
        fut = self._sessions.get(session_id, {}).get("pending", {}).get(request_id)
        return fut is not None and not fut.done()

    async def say(self, session_id: str, words: list[dict[str, Any]]) -> None:
        if session_id in self._sessions:
            self._sessions[session_id].setdefault("said", []).extend(words)

    @staticmethod
    def _heard(state: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
        """ADR-266: the owner's words that came in, read between two steps like the real agents do."""
        words = state.pop("said", [])
        return [str(w["text"]) for w in words], (
            {"type": "owner_words_read", "ids": [w["id"] for w in words]} if words else None)

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None:
        # ADR-007: the platform does not rely on resume; recovery starts a new run.
        raise AdapterError("mock adapter does not support resume")

    async def stream_events(self, session_id: str) -> AsyncIterator[dict[str, Any]]:
        state = self._sessions[session_id]
        role = state["role"]
        steps = {"developer": self._develop, "planner": self._plan, "answerer": self._answer,
                 "aligner": self._align, "operator": self._operate, CHAT_ROLE: self._chat,
                 CHAT_WORK_ROLE: self._chat_work}
        gen = steps.get(role, self._review)(state)
        async for event in gen:
            if state["cancelled"]:
                yield {"type": "message", "text": "cancelled by platform"}
                return
            yield event
            await asyncio.sleep(0)
        yield {"type": "done"}

    # ---------------------------------------------------------------- aligner (ADR-265)
    async def _align(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ctx = state["context"]
        if ctx.get("scenario") == "align_fail":
            raise AdapterError("mock aligner failed on purpose")
        title = ctx["task"]["title"]
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] drawing a sketch"}
        yield parse_align({"needed": ctx.get("scenario") != "align_clear", **mock_proposal(
            title + ("（" + "；".join(ctx["feedback"]) + "）" if ctx.get("feedback") else ""))})
        yield {"type": "usage", "input_tokens": 80, "output_tokens": 40}

    # ---------------------------------------------------------------- operator (ADR-201)
    async def _operate(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Works in a terminal: types `echo` with a marker, then says done once the marker is on the screen.
        A goal that mentions "danger" first asks for a command that needs the owner's OK; "password" asks the
        owner to take over; "fail" fails."""
        ctx = state["context"]
        goal = str(ctx.get("goal") or "")
        screen = str(ctx.get("screen") or "")
        if "fail" in goal:
            raise AdapterError("mock operator failed on purpose")
        marker = "mock-agent-was-here"
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] reading the screen"}
        if "password" in goal:
            step = {"say": "需要输入密码，请你接管输入。", "command": "", "status": "need_owner", "wait_seconds": 0}
        elif "install" in goal and int(ctx.get("step") or 1) == 1:   # ADR-203: a change, for look-only tests
            step = {"say": "先装一个包。", "command": "pip install mock-pkg", "status": "continue", "wait_seconds": 30}
        elif "danger" in goal and "rm -rf /tmp/mock-agent-dir" not in screen and int(ctx.get("step") or 1) == 1:
            step = {"say": "先清理临时目录。", "command": "rm -rf /tmp/mock-agent-dir", "status": "continue",
                    "wait_seconds": 30}
        elif "mock-wait" in goal and not ctx.get("nudge"):   # ADR-221: waits without typing (for the nudge tests)
            step = {"say": "命令还在跑，我再等它输出结果。", "command": "", "status": "continue", "wait_seconds": 1800}
        elif marker in screen.replace(f"echo {marker}", ""):
            step = {"say": f"屏幕上已经有 {marker}，做完了。", "command": "", "status": "done", "wait_seconds": 0}
        else:
            step = {"say": f"打印一个标记看看终端能不能用（第 {ctx.get('step')} 步）。", "command": f"echo {marker}",
                    "status": "continue", "wait_seconds": 20}
        if ctx.get("nudge"):   # ADR-221: asked what it is doing, it says so first
            step["say"] = f"（被催）我在做：{step['say']}"
        yield parse_operator(step)
        yield {"type": "usage", "input_tokens": 50, "output_tokens": 10}

    # ---------------------------------------------------------------- chat (ADR-222)
    async def _chat(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """The answerer's canned reply, streamed in pieces, with one read step and the turn number of the
        session ("第 2 轮" = the session was resumed). Scenario chat_slow streams slowly (to test 停下)."""
        ctx = state["context"]
        session = state.get("session_id", "")
        final: dict[str, Any] | None = None
        async for event in self._answer(state):
            if event.get("type") == "answer.result":
                final = event
            elif event.get("type") != "message":
                yield event
        if final is None:
            return
        turn = CHAT_TURNS.get(session, 0) + 1
        CHAT_TURNS[session] = turn
        yield {"type": "tool_call", "tool": "Read", "args": {"file_path": "README.md"}, "id": f"read-{turn}"}
        yield {"type": "tool_result", "id": f"read-{turn}", "error": False, "text": "# Demo\n一个演示项目。"}
        text = f"{final['reply']}（第 {turn} 轮）"
        if "建个任务" in str(ctx.get("history") or ""):
            text += "\n建议任务：按刚才说的做"
        slow = ctx.get("scenario") == "chat_slow"
        step = 4 if slow else 12
        for i in range(0, len(text), step):
            yield {"type": "text_delta", "text": text[i:i + step]}
            await asyncio.sleep(0.25 if slow else 0)
        yield {"type": "session", "session_id": session}
        yield parse_chat_reply(text)
        yield {"type": "usage", "input_tokens": 40, "output_tokens": 12, "model": "mock-chat"}

    async def _chat_work(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """ADR-224: works in the conversation's worktree like Claude Code: writes the owner's words into
        chat_notes.md (one line per turn). Words with "danger" first ask to run `rm -rf build` (`git push`
        when they mention that) and wait for the owner's answer; with "slow" it streams slowly."""
        ctx = state["context"]
        session = state.get("session_id", "")
        ws = Path(state["workspace"])
        history = ctx.get("history") or []
        last = next((m["text"] for m in reversed(history) if m.get("who") == "owner"), "")
        if "大活" in last and ctx.get("may_align"):   # ADR-265
            yield {"type": "session", "session_id": session}
            yield parse_chat_reply("先看一眼草图。\n```aiops-align\n" + json.dumps(mock_proposal(last[:40])) + "\n```")
            return
        turn = CHAT_TURNS.get(session, 0) + 1
        CHAT_TURNS[session] = turn
        note = ""
        if "danger" in last:
            request_id = uuid.uuid4().hex
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            state.setdefault("pending", {})[request_id] = fut
            args = {"command": "git push origin main" if "git push" in last else "rm -rf build"}
            yield {"type": "tool_call", "tool": "Bash", "args": args, "id": f"bash-{turn}"}
            yield {"type": "permission_request", "request_id": request_id, "tool": "Bash",
                   "input": args, "cwd": str(ws), "person_only": person_only(args),
                   "reason": "shell command outside the allowlist", "risk": "high"}
            decision = await fut
            note = "（删 build：允许了）" if decision.get("approved") else "（删 build：被拒绝了）"
            yield {"type": "tool_result", "id": f"bash-{turn}", "error": not decision.get("approved"),
                   "text": "" if decision.get("approved") else f"Denied: {decision.get('reason') or ''}"}
        target = ws / "chat_notes.md"
        yield {"type": "tool_call", "tool": "Write" if not target.exists() else "Edit",
               "args": {"file_path": str(target)}, "id": f"edit-{turn}"}
        with target.open("a", encoding="utf-8") as f:
            f.write(f"- {last.splitlines()[0] if last else ''}\n")
            if ctx.get("relay_fix"):   # ADR-267: what the mock reviewer looks for
                f.write("- raise ValueError when the input is missing\n")
        yield {"type": "tool_result", "id": f"edit-{turn}", "error": False, "text": f"Updated {target.name}"}
        if "画给我看" in last or ctx.get("relay_fix"):
            leave_preview(ws, "first", last[:40])
            leave_preview(ws, "final", last[:40])
        if "等我说" in last:   # ADR-266: at work until the owner says something, at most 15 s
            for _ in range(150):
                if state.get("said") or state["cancelled"]:
                    break
                await asyncio.sleep(0.1)
        heard, event = self._heard(state)
        if event:
            yield event
            with target.open("a", encoding="utf-8") as f:
                f.writelines(f"- 中途：{w}\n" for w in heard)
            note += f"（中途听到：{'；'.join(heard)}）"
        text = f"改好了：在 chat_notes.md 记下了「{last[:40]}」{note}（第 {turn} 轮）"
        slow = "slow" in last
        for i in range(0, len(text), 4 if slow else 12):
            yield {"type": "text_delta", "text": text[i:i + (4 if slow else 12)]}
            await asyncio.sleep(0.25 if slow else 0)
        yield {"type": "session", "session_id": session}
        yield parse_chat_reply(text)
        yield {"type": "usage", "input_tokens": 60, "output_tokens": 20, "model": "mock-chat"}

    # ---------------------------------------------------------------- answerer (ADR-138)
    async def _answer(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """A canned reply that quotes the owner's last words, so tests can see who answered what."""
        ctx = state["context"]
        if ctx.get("scenario") == "answer_fail":
            raise AdapterError("mock answerer failed on purpose")
        history = ctx.get("history") or []
        last = next((m["text"] for m in reversed(history) if m.get("who") == "owner"), "")
        purpose = ctx.get("purpose", "first")
        tasks = ctx.get("tasks") or []
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] answering"}
        if purpose == "distill":   # ADR-166: merge the first two entries, keep the rest as they are
            ids = [int(i) for i in ctx.get("ids") or []]
            groups = ([{"ids": ids[:2], "title": "合并后的规则", "rule": "合并后的一条通用规则",
                        "check": "提交前自查", "category": "general"}] if len(ids) >= 2 else []) + \
                [{"ids": [i]} for i in ids[2:]]
            yield parse_answer({"reply": json.dumps(groups, ensure_ascii=False), "intent": "chat", "plan": [],
                                "suggested_task": ""})
            return
        if purpose == "video_summary":   # ADR-209: a summary in the sections the platform asks for
            material = str(ctx.get("material") or "")
            title = next((ln[7:] for ln in material.splitlines() if ln.startswith("Title: ")), "")
            has_text = "Transcript: none" not in material
            yield parse_answer({"reply": (f"## 一句话\n视频「{title}」讲的是"
                                          + ("把每天的工作写成一句话" if has_text else "（只有标题和简介，内容是猜的）")
                                          + "。\n\n## 想表达什么\n少即是多。\n\n## 要点\n- [00:01] 开头\n\n"
                                          "## 值得注意\n机器转写可能有错字。\n\n"
                                          "## 可以怎么用\n- 头脑风暴：周报改成一句话"
                                          + (f"\n\n## 画面里有什么\n看了 {len(ctx['images'])} 张关键画面"
                                             + ("，参考了视觉模型的描述" if "vision model" in material else "")
                                             + "。" if ctx.get("images") else "")
                                          + ("\n\n## 生成提示词\n### 整体设定\n- 主题与目的：一句话周报\n"
                                             "### 分镜\n#### 镜头 1 ［00:00–00:21］\n- 主体：讲解的人\n"
                                             "### 一段式提示词\n一个人在红色背景前讲解一句话周报。\n"
                                             "EN: A person explains one-line weekly reports.\n"
                                             "### 负面提示词\n画面闪烁" if ctx.get("gen_prompt") else "")),
                                "intent": "chat", "plan": [], "suggested_task": ""})
            yield {"type": "usage", "input_tokens": 300, "output_tokens": 60}
            return
        if purpose == "reflect":   # ADR-140: a self-review with one general rule
            yield parse_answer({"reply": f"[mock {self.simulated_provider}] 复盘：第一次提交前没有逐条核对验收标准。",
                                "intent": "chat", "plan": ["提交前逐条核对验收标准，并为每一条补上对应的测试"],
                                "suggested_task": ""})
            return
        watched = "".join(f"（看了视频「{v.get('title') or v.get('url')}」：{v.get('status')}）"
                          for v in ctx.get("videos") or [])   # ADR-209: tests see what the agent was given
        watched += "".join(f"（读了网页「{p.get('title')}」{len(p.get('text') or '')} 字"
                           + (f"，字幕 {len(p['captions'])} 字" if p.get("captions") else "")
                           + ("，没读到字幕" if p.get("captions_missing") else "")
                           + (f"，选中「{p['selection'][:40]}」" if p.get("selection") else "")
                           + (f"，看了 {len(p['images'])} 张图" if p.get("images") else "")
                           + (f"，有 {len(p['links'])} 个链接，例如 [{p['links'][0]['title']}]({p['links'][0]['url']})"
                              if p.get("links") else "") + "）"
                           for p in ctx.get("pages") or [])   # ADR-231
        if purpose in ("brainstorm", "brainstorm_summary"):   # ADR-198: says who it heard, so tests see the order
            heard = [m["who"] for m in history if m.get("who") != "owner"]
            if purpose == "brainstorm_summary":
                reply = (f"[mock {self.simulated_provider}] **结论** 关于「{last[:80]}」：可以先小范围试。"
                         "\n"
                         "**共识** 先试再定。\n**分歧** 无。\n**建议下一步** 写个最小版本。"
                         f"（读了 {len(heard)} 条发言）")
            else:
                side = {"pro": "正方", "con": "反方"}.get(str(ctx.get("side") or ""), "")
                reply = (f"[mock {self.simulated_provider}] {side + '：' if side else ''}我对「{last[:80]}」的看法"
                         f"（之前 {len(heard)} 条发言" + (f"，最后是 {heard[-1]}" if heard else "") + "）")
                machines = ctx.get("machines") or []
                seen = ctx.get("observations") or []
                already = any("[on " in str(m.get("text")) for m in history)
                if machines and not seen and not already and ctx.get("machine_rounds_left"):
                    # ADR-203: the first speaker looks at the first machine before it speaks
                    yield parse_answer({"reply": f"我先去 {machines[0]['name']} 上看看。", "intent": "chat", "plan": [],
                                        "suggested_task": "", "machine_work": [
                                            {"machine": machines[0]["name"], "goal": "看看终端能不能用"}]})
                    yield {"type": "usage", "input_tokens": 100, "output_tokens": 20}
                    return
                for o in seen:
                    reply += f"\n在 {o['machine']} 上看到：" + "；".join(
                        st["say"] for st in o.get("steps") or [] if st.get("say"))
            yield parse_answer({"reply": reply + watched, "intent": "chat", "plan": [],
                                "suggested_task": "做个最小版本" if purpose == "brainstorm_summary" else ""})
            yield {"type": "usage", "input_tokens": 100, "output_tokens": 20}
            return
        if purpose == "conclusion":
            reply = f"[mock {self.simulated_provider}] 结论：任务已完成。{str(ctx.get('outcome', ''))[:200]}"
        elif purpose == "review":
            reply = f"[mock {self.simulated_provider}] 审核意见：同意开发的理解，注意测试覆盖。"
        elif tasks:
            reply = f"[mock {self.simulated_provider}] 收到：{last[:200]}。我会按计划完成 {len(tasks)} 个任务。"
        else:
            reply = f"[mock {self.simulated_provider}] 回答：{last[:200]}"
        yield parse_answer({"reply": reply + watched, "intent": "task" if tasks else "question",
                            "plan": ["读需求", "改代码", "跑测试"] if tasks and purpose == "first" else [],
                            "suggested_task": ""})

    # ---------------------------------------------------------------- planner
    async def _plan(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """A fixed three-step breakdown (design -> implement -> test); feedback adds a fourth step."""
        ctx = state["context"]
        goal = ctx["task"]["title"]
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] planning: {goal}"}
        if ctx.get("scenario") == "plan_invalid":
            yield {"type": "message", "text": "returning a breakdown with a forward dependency"}
            raise AdapterError("planner returned subtask 0 depending on 1; dependencies must point at earlier subtasks")
        subtasks = [
            {"title": f"{goal}: design the interface", "description": f"Decide the module layout for: {goal}",
             "acceptance_criteria": ["interface documented in the module docstring"], "depends_on": [], "number": 1},
            {"title": f"{goal}: implement", "description": f"Implement: {goal}",
             "acceptance_criteria": ["behaviour matches the goal", "invalid input is rejected"], "depends_on": [1],
             "number": 2},
            {"title": f"{goal}: tests", "description": "Cover the new behaviour with tests",
             "acceptance_criteria": ["tests cover the happy path and invalid input"], "depends_on": [2], "number": 3},
        ]
        for fb in ctx.get("feedback") or []:
            subtasks.append({"title": f"{goal}: {str(fb)[:80]}", "description": f"Requested by the human: {fb}",
                             "acceptance_criteria": [str(fb)[:200]], "depends_on": [2], "number": len(subtasks) + 1})
        yield parse_plan({"summary": f"Mock breakdown of '{goal}' into {len(subtasks)} steps "
                                     f"(simulated by {self.simulated_provider})."
                                     + "".join(f"（看了视频「{v.get('title')}」）"
                                               for v in ctx["task"].get("videos") or []),
                                "subtasks": subtasks})

    # ---------------------------------------------------------------- developer
    async def _assist(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Tester: adds an edge-case test file. Fixer: rewrites the failing test file correctly (ADR-034).
        Scenario "tester_edits_impl" makes the tester also touch the implementation (must be discarded)."""
        ctx = state["context"]
        role = ctx["assist_role"]
        task_id = int(ctx["task"]["id"])
        ws = Path(state["workspace"])
        module, func = f"feature_{task_id}", f"handle_{task_id}"
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] {role}: reading the developer's commit"}
        if role == "tester":
            extra = ws / "tests" / f"test_{module}_edge.py"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text("\n".join([f"from {module} import {func}", "", "",
                                         "def test_zero_is_accepted():",
                                         f'    assert {func}(0) == {{"task": {task_id}, "value": 0}}', ""]))
            yield {"type": "file_changed", "path": f"tests/{extra.name}", "change": "added"}
            if ctx.get("scenario") == "tester_edits_impl":
                impl = ws / f"{module}.py"
                impl.write_text(impl.read_text() + "\n# tester was here\n")
                yield {"type": "file_changed", "path": impl.name, "change": "modified"}
        else:
            test = ws / "tests" / f"test_{module}.py"
            text = test.read_text() if test.exists() else ""
            fixed = text.replace(f'"task": {task_id + 1}', f'"task": {task_id}')
            test.write_text(fixed)
            yield {"type": "file_changed", "path": f"tests/{test.name}", "change": "modified"}
        yield {"type": "usage", "model": f"mock-{self.simulated_provider}", "input_tokens": 50, "output_tokens": 20,
               "source_accuracy": "simulated"}

    async def _write_document(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Document task: a Markdown report; the Sources section arrives in rework (ADR-036)."""
        ctx = state["context"]
        cycle = int(ctx.get("cycle", 1))
        task = ctx["task"]
        out = Path(state["workspace"]) / task["deliverable_dir"] / "report.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        text = [f"# {task['title']}", "", task.get("description") or "", "", "## Findings", "",
                *[f"- {c}: covered" for c in task.get("acceptance_criteria") or []], ""]
        if cycle > 1 or ctx.get("scenario") == "pass":
            text += ["## Sources", "", "- simulated source (mock)", ""]
        out.write_text("\n".join(text))
        yield {"type": "file_changed", "path": f"{task['deliverable_dir']}/report.md", "change": "written"}
        yield {"type": "usage", "model": f"mock-{self.simulated_provider}", "input_tokens": 600 * cycle,
               "output_tokens": 300, "source_accuracy": "simulated"}

    async def _develop(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ctx = state["context"]
        if ctx.get("assist_role"):
            async for event in self._assist(state):
                yield event
            return
        if ctx["task"].get("kind") == "document":
            async for event in self._write_document(state):
                yield event
            return
        scenario = ctx.get("scenario", "reject_once")
        cycle = int(ctx.get("cycle", 1))
        task_id = int(ctx["task"]["id"])
        ws = Path(state["workspace"])
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] cycle {cycle}: reading task"}
        if scenario == "dev_crash":
            raise AdapterError("simulated agent crash")
        if scenario == "provider_limit_once":
            from app.config import get_settings

            marker = Path(get_settings().workspace_root) / f".mock-limited-{task_id}"
            if not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                raise AdapterError("Claude AI usage limit reached|1764835200")
        if scenario == "dev_crash_once":
            from app.config import get_settings

            marker = Path(get_settings().workspace_root) / f".mock-crashed-{task_id}"
            if not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                raise AdapterError("simulated agent crash (first run only)")
        if scenario == "dev_timeout":
            await asyncio.sleep(3600)
        if scenario == "no_change":   # ADR-165: finishes without touching a file
            yield {"type": "message", "text": "nothing to change: the branch already has it"}
            return
        tool_note = ""
        if scenario == "tool_approval" and cycle == 1:
            request_id = uuid.uuid4().hex
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            state.setdefault("pending", {})[request_id] = fut
            yield {"type": "permission_request", "request_id": request_id, "tool": "Bash",
                   "input": {"command": "pip install requests"}, "cwd": str(ws),
                   "reason": "shell command outside the allowlist (network access)", "risk": "high"}
            decision = await fut
            tool_note = "approved" if decision.get("approved") else "denied"
            yield {"type": "message", "text": f"tool request was {tool_note}: {decision.get('reason', '')}"}
        if scenario == "preview_and_words":   # ADR-266: shows a first version, then works until the owner speaks
            leave_preview(ws, "first", ctx["task"]["title"])
            for _ in range(150):
                if state.get("said") or cycle > 1:
                    break
                await asyncio.sleep(0.1)
            leave_preview(ws, "final", ctx["task"]["title"])
        heard, read = self._heard(state)
        if read:
            yield read
            (ws / "words.txt").write_text("\n".join(heard) + "\n", encoding="utf-8")
        findings = ctx.get("findings") or []
        validate = cycle > 1 or scenario in ("pass", "preview_and_words")
        module = f"feature_{task_id}"
        impl = ws / f"{module}.py"
        test = ws / "tests" / f"test_{module}.py"
        func = f"handle_{task_id}"
        body = [
            f'"""{ctx["task"]["title"]}"""' + (f"\n# install request {tool_note}" if tool_note else ""),
            "",
            "",
            f"def {func}(value):",
        ]
        if validate:
            body += [
                "    if value is None:",
                '        raise ValueError("value is required")',
            ]
        body += [f'    return {{"task": {task_id}, "value": value}}', ""]
        yield {"type": "tool_call", "tool": "write_file", "args": {"path": impl.name}}
        impl.write_text("\n".join(body))
        yield {"type": "file_changed", "path": impl.name, "change": "modified" if cycle > 1 else "added"}

        expected = task_id + 1 if (scenario == "break_tests" and cycle == 1) else task_id
        tests = [
            "import pytest",
            "",
            f"from {module} import {func}",
            "",
            "",
            "def test_returns_payload():",
            f'    assert {func}(1) == {{"task": {expected}, "value": 1}}',
            "",
        ]
        if validate:
            tests += [
                "",
                "def test_rejects_none():",
                "    with pytest.raises(ValueError):",
                f"        {func}(None)",
                "",
            ]
        test.parent.mkdir(parents=True, exist_ok=True)
        yield {"type": "tool_call", "tool": "write_file", "args": {"path": f"tests/{test.name}"}}
        test.write_text("\n".join(tests))
        yield {"type": "file_changed", "path": f"tests/{test.name}", "change": "written"}
        if findings:
            yield {"type": "message", "text": f"addressed {len(findings)} review finding(s)"}
        yield {
            "type": "usage", "model": f"mock-{self.simulated_provider}",
            "input_tokens": 1200 * cycle, "output_tokens": 400, "source_accuracy": "simulated",
        }

    # ---------------------------------------------------------------- reviewer
    async def _review(self, state: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ctx = state["context"]
        scenario = ctx.get("scenario", "reject_once")
        diff_text: str = ctx.get("diff", "")
        tests = ctx.get("test_result") or {}
        sha = str(ctx.get("commit_sha", ""))[:10]
        yield {"type": "message", "text": f"[mock {self.simulated_provider}] reviewing {sha}"}
        yield {"type": "tool_call", "tool": "read_diff", "args": {"bytes": len(diff_text)}}
        findings: list[dict[str, Any]] = []
        file_match = re.search(r"^\+\+\+ b/(feature_\d+\.py)$", diff_text, re.M)
        impl_file = file_match.group(1) if file_match else ""
        if not tests.get("passed", False) and not tests.get("not_run"):
            findings.append({
                "severity": "critical", "file": "tests/", "line": None,
                "summary": "Automated tests fail",
                "evidence": (tests.get("output") or "")[-500:],
                "suggestion": "Fix the failing tests before review can pass.",
            })
        document = (ctx.get("task") or {}).get("kind") == "document"
        if document and "## Sources" not in diff_text and scenario != "pass":
            findings.append({
                "severity": "major", "file": f"{ctx['task'].get('deliverable_dir', '')}/report.md", "line": None,
                "summary": "No sources", "evidence": "the report has no Sources section",
                "suggestion": "Add a Sources section listing where each finding comes from.",
            })
        if not document and "raise ValueError" not in diff_text and scenario != "pass":
            findings.append({
                "severity": "major", "file": impl_file, "line": 4,
                "summary": "No validation for missing input",
                "evidence": "handler accepts None and returns it unchanged",
                "suggestion": "Raise ValueError when value is None and add a test for it.",
            })
        if scenario == "always_reject":
            findings.append({
                "severity": "major", "file": impl_file, "line": 1,
                "summary": "Reviewer is never satisfied (always_reject scenario)",
                "evidence": "mock scenario", "suggestion": "Escalate to a human.",
            })
        for f in findings:
            yield {"type": "message", "text": f"finding: {f['severity']} {f['summary']}"}
        verdict = "changes_requested" if findings else "pass"
        yield {
            "type": "usage", "model": f"mock-{self.simulated_provider}",
            "input_tokens": 800 + len(diff_text) // 4, "output_tokens": 200, "source_accuracy": "simulated",
        }
        yield {
            "type": "review.result", "verdict": verdict, "findings": findings,
            "summary": "Looks good." if verdict == "pass" else f"{len(findings)} issue(s) must be fixed.",
        }
