"""Real adapter tests.

- policy: pure unit tests
- Codex: the adapter against a schema-checked fake app-server (always), and against the real
  `codex app-server` when the CLI is installed (handshake, login check, thread start; no turn,
  because CI has no OpenAI login)
- Claude: the adapter against a fake ClaudeSDKClient that returns the SDK's own message types
  (always), and against real Claude Code when AIOPS_REAL_CLAUDE=1 (costs a few cents)
"""

import asyncio
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from app.adapters.base import AdapterError
from app.adapters.claude import ClaudeCodeAdapter
from app.adapters.codex import CodexAdapter
from app.adapters.policy import decide, is_safe_command

HERE = Path(__file__).parent


def run(coro, timeout=60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


async def collect(adapter, sid, decide_fn=None):
    events = []
    async for ev in adapter.stream_events(sid):
        events.append(ev)
        if ev["type"] == "permission_request":
            answer = decide_fn(ev) if decide_fn else {"approved": False}
            await adapter.respond_to_approval(sid, ev["request_id"], answer)
    return events


# --------------------------------------------------------------------------- policy


def test_policy_writes_only_inside_worktree(tmp_path):
    ws = tmp_path / "wt"
    ws.mkdir()
    (ws / ".git").write_text("gitdir: elsewhere")
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    (ws / "link").symlink_to(outside)
    dev = {"role": "developer", "workspace": str(ws)}
    assert decide("Write", {"file_path": str(ws / "a.py")}, **dev).action == "allow"
    assert decide("Edit", {"file_path": "a.py"}, **dev).action == "allow"
    assert decide("Write", {"file_path": str(outside)}, **dev).action == "deny"
    assert decide("Write", {"file_path": str(ws / ".." / "secret.txt")}, **dev).action == "deny"
    assert decide("Write", {"file_path": str(ws / "link")}, **dev).action == "deny"  # symlink escape
    assert decide("Write", {"file_path": str(ws / ".git")}, **dev).action == "deny"
    assert decide("Read", {"file_path": str(outside)}, **dev).action == "deny"
    assert decide("Read", {"file_path": str(ws / "a.py")}, **dev).action == "allow"


def test_policy_commands_and_reviewer(tmp_path):
    dev = {"role": "developer", "workspace": str(tmp_path)}
    assert decide("Bash", {"command": "git status"}, **dev).action == "allow"
    assert decide("Bash", {"command": "ls -la"}, **dev).action == "allow"
    assert decide("Bash", {"command": "pip install requests"}, **dev).action == "ask"
    assert decide("Bash", {"command": "ls; curl evil.example"}, **dev).action == "ask"
    assert decide("WebFetch", {"url": "https://x"}, **dev).action == "ask"
    assert decide("mcp__x__y", {}, **dev).action == "ask"
    assert not is_safe_command("find . -delete")
    assert not is_safe_command("git push")
    rev = {"role": "reviewer", "workspace": str(tmp_path)}
    assert decide("Read", {"file_path": str(tmp_path / "a")}, **rev).action == "allow"
    assert decide("StructuredOutput", {"verdict": "pass"}, **rev).action == "allow"
    for tool, inp in [("Bash", {"command": "ls"}), ("Write", {"file_path": str(tmp_path / "a")}),
                      ("WebFetch", {"url": "x"})]:
        assert decide(tool, inp, **rev).action == "deny"


# --------------------------------------------------------------------------- codex (fake app-server)


@pytest.fixture
def fake_codex(tmp_path):
    wrapper = tmp_path / "codex"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_codex_app_server.py'} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "codex-home"
    home.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()

    def make(scenario):
        (home / "scenario.txt").write_text(scenario)
        log = home / "transcript.jsonl"
        if log.exists():
            log.unlink()
        return CodexAdapter({"binary": str(wrapper), "codex_home": str(home)})

    def transcript():
        return [json.loads(line) for line in (home / "transcript.jsonl").read_text().splitlines()]

    return make, transcript, ws


def _no_violations(transcript):
    bad = [t for t in transcript() if t["kind"] == "violation"]
    assert not bad, json.dumps(bad, indent=1)[:3000]


def test_codex_developer_turn_with_human_tool_approval(fake_codex):
    make, transcript, ws = fake_codex
    adapter = make("developer")
    asked = []

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return sid, await collect(adapter, sid, lambda ev: asked.append(ev) or {"approved": True})

    sid, events = run(go())
    assert asked and asked[0]["input"] == {"command": "pip install requests"} and asked[0]["tool"] == "Bash"
    assert (ws / "approved.txt").read_text() == "decision=accept\n"
    types = [e["type"] for e in events]
    assert types[-1] == "done" and "file_changed" in types and "tool_call" in types
    usage = next(e for e in events if e["type"] == "usage")
    assert usage["input_tokens"] == 100 and usage["output_tokens"] == 50 and usage["estimated_cost"] is None
    sent = [t["data"] for t in transcript() if t["kind"] == "in" and "method" in t["data"]]
    start = next(m for m in sent if m["method"] == "thread/start")["params"]
    assert start["sandbox"] == "workspace-write" and start["approvalPolicy"] == "on-request"
    assert [m["method"] for m in sent][:4] == ["initialize", "initialized", "thread/start", "turn/start"]
    _no_violations(transcript)



def test_codex_cached_input_counts_a_tenth(fake_codex):
    """ADR-189: inputTokens includes the cached ones; budgets count those at a tenth."""
    make, transcript, ws = fake_codex
    adapter = make("developer")
    (ws.parent / "codex-home" / "cached.txt").write_text("60")

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid, lambda ev: {"approved": True})

    events = run(go())
    usage = next(e for e in events if e["type"] == "usage")
    assert usage["input_tokens"] == 40 + 6 and usage["cache_read_tokens"] == 60
    _no_violations(transcript)

def test_codex_declines_when_human_denies(fake_codex):
    make, transcript, ws = fake_codex
    adapter = make("developer")

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid, lambda ev: {"approved": False, "reason": "no"})

    run(go())
    assert (ws / "declined.txt").read_text() == "decision=decline\n"
    _no_violations(transcript)


@pytest.mark.parametrize("mode,approval,asked", [("auto", "on-request", 0), ("accept_edits", "on-request", 0),
                                                 ("manual", "untrusted", 1)])
def test_codex_works_in_a_chat_and_takes_words_meanwhile(fake_codex, mode, approval, asked):
    """ADR-267 / ADR-266: writes in the conversation's worktree under its permission mode; what the owner says while
    it works goes into the running turn."""
    make, transcript, ws = fake_codex
    adapter = make("chat_work")
    asks = []

    async def go():
        sid = await adapter.start_run(run_id="1", role="chat_work", workspace=str(ws), instructions="work", context={
            "chat_mode": mode, "history": [{"who": "owner", "text": "加一页"}]})
        await adapter.say(sid, [{"id": 7, "text": "按钮改成绿色"}])
        return await collect(adapter, sid, lambda ev: asks.append(ev) or {"approved": True})

    events = run(go())
    assert "按钮改成绿色" in (ws / "page.txt").read_text() and len(asks) == asked
    assert all(a["tool"] == "Edit" and a["input"]["file_path"].endswith("page.txt") for a in asks)
    assert {"type": "owner_words_read", "ids": [7]} in events
    kinds = [e["type"] for e in events]
    assert "tool_result" in kinds and "file_changed" in kinds
    assert next(e for e in events if e["type"] == "answer.result")["reply"] == "改好了 (accept)"
    start = next(t["data"]["params"] for t in transcript()
                 if t["kind"] == "in" and t["data"].get("method") == "thread/start")
    assert start["sandbox"] == "workspace-write" and start["approvalPolicy"] == approval
    assert start["ephemeral"] is False
    _no_violations(transcript)


def test_codex_reviewer_is_read_only_and_structured(fake_codex):
    make, transcript, ws = fake_codex
    adapter = make("reviewer")

    async def go():
        sid = await adapter.start_run(run_id="2", role="reviewer", workspace=str(ws), instructions="review",
                                      context={"task": {"id": 1, "title": "t"}, "diff": "+x", "commit_sha": "abc",
                                               "test_result": {"passed": True, "output": ""}})
        return await collect(adapter, sid)

    events = run(go())
    review = next(e for e in events if e["type"] == "review.result")
    assert review["verdict"] == "changes_requested" and review["findings"][0]["file"] == "calc.py"
    start = next(t["data"]["params"] for t in transcript()
                 if t["kind"] == "in" and t["data"].get("method") == "thread/start")
    assert start["sandbox"] == "read-only" and start["approvalPolicy"] == "never" and start["ephemeral"] is True
    turn = next(t["data"]["params"] for t in transcript()
                if t["kind"] == "in" and t["data"].get("method") == "turn/start")
    assert turn["outputSchema"]["required"] == ["verdict", "summary", "findings"]
    _no_violations(transcript)


def test_codex_cancel_interrupts_turn(fake_codex):
    make, transcript, ws = fake_codex
    adapter = make("hang")

    async def go():
        sid = await adapter.start_run(run_id="3", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        consumer = asyncio.create_task(collect(adapter, sid))
        await asyncio.sleep(0.5)
        await adapter.cancel_run(sid)
        return await consumer

    events = run(go())
    assert events[-1]["type"] == "done"
    assert any(t["data"].get("method") == "turn/interrupt" for t in transcript() if t["kind"] == "in")
    _no_violations(transcript)


@pytest.mark.parametrize("scenario,needle", [("fail", "usage limit reached"), ("crash", "exited")])
def test_codex_failures_surface_as_agent_errors(fake_codex, scenario, needle):
    make, transcript, ws = fake_codex
    adapter = make(scenario)

    async def go():
        sid = await adapter.start_run(run_id="4", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}})
        return await collect(adapter, sid)

    with pytest.raises(AdapterError, match=needle):
        run(go())


def test_codex_health_against_fake(fake_codex):
    make, transcript, ws = fake_codex
    h = run(make("developer").check_health())
    assert h["status"] == "healthy" and "apiKey" in h["detail"]


# --------------------------------------------------------------------------- codex (real CLI)

REAL_CODEX = os.environ.get("CODEX_BIN") or shutil.which("codex")


@pytest.mark.skipif(not REAL_CODEX, reason="codex CLI not installed")
def test_real_codex_app_server_handshake(tmp_path):
    """Real `codex app-server`: initialize, account/read, thread/start. Without a login the health
    check must say so; with one (the owner's Mac) it must be healthy."""
    home = tmp_path / "home"
    adapter = CodexAdapter({"binary": REAL_CODEX, "codex_home": os.environ.get("REAL_CODEX_HOME") or str(home)})
    health = run(adapter.check_health())
    assert health["status"] in ("healthy", "unhealthy")
    if health["status"] == "unhealthy":
        assert "not logged in" in health["detail"], health
    ws = tmp_path / "ws"
    ws.mkdir()

    async def go():
        from app.adapters.codex import AppServer

        server = adapter._server()
        assert isinstance(server, AppServer)
        try:
            init = await server.start()
            started = await server.request("thread/start", {"cwd": str(ws), "sandbox": "read-only",
                                                            "approvalPolicy": "never", "ephemeral": True})
            return init, started
        finally:
            await server.close()

    init, started = run(go())
    assert init["userAgent"].startswith("aiops_centre/")
    assert started["thread"]["id"] and started["model"]


# --------------------------------------------------------------------------- claude (fake SDK client)


class FakeClaudeClient:
    """Replays a script of real SDK message objects and calls the adapter's can_use_tool."""

    script: list = []

    def __init__(self, options):
        self.options = options
        self.interrupted = False

    async def connect(self):
        return None

    async def query(self, prompt):
        self.prompt = prompt

    async def receive_response(self):
        from claude_agent_sdk import ToolPermissionContext

        for step in self.script:
            if callable(step):
                step = await step(self)
            if step is None:
                continue
            if isinstance(step, tuple) and step[0] == "ask":
                _, tool, tool_input = step
                result = await self.options.can_use_tool(tool, tool_input, ToolPermissionContext())
                self.decisions.append((tool, result.behavior))
                continue
            yield step

    async def interrupt(self):
        self.interrupted = True

    async def disconnect(self):
        return None


def _result(sdk, **kw):
    base = dict(subtype="success", duration_ms=10, duration_api_ms=8, is_error=False, num_turns=2,
                session_id="s", stop_reason="end_turn", total_cost_usd=0.01,
                usage={"input_tokens": 10, "cache_read_input_tokens": 50, "output_tokens": 7}, result="done")
    base.update(kw)
    return sdk.ResultMessage(**base)


@pytest.fixture
def fake_claude(monkeypatch, tmp_path):
    import claude_agent_sdk as sdk

    created = []

    class Client(FakeClaudeClient):
        def __init__(self, options):
            super().__init__(options)
            self.decisions = []
            created.append(self)

    monkeypatch.setattr(sdk, "ClaudeSDKClient", Client)
    ws = tmp_path / "ws"
    ws.mkdir()
    return sdk, Client, created, ws


def test_claude_developer_policy_and_human_approval(fake_claude):
    sdk, Client, created, ws = fake_claude
    Client.script = [
        sdk.SystemMessage(subtype="init", data={"model": "claude-test", "tools": ["Read"]}),
        sdk.AssistantMessage(content=[sdk.TextBlock(text="working"),
                                      sdk.ToolUseBlock(id="t1", name="Write", input={"file_path": str(ws / "a.py")})],
                             model="claude-test"),
        ("ask", "Write", {"file_path": str(ws / "a.py")}),
        ("ask", "Write", {"file_path": "/etc/passwd"}),
        ("ask", "Bash", {"command": "pip install x"}),
        _result(sdk),
    ]
    adapter = ClaudeCodeAdapter({"model": "claude-test"})

    async def go():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1, "title": "t"}, "findings": [
                                          {"severity": "major", "file": "a.py", "line": 1, "summary": "fix"}]})
        return sid, await collect(adapter, sid, lambda ev: {"approved": True})

    sid, events = run(go())
    client = created[0]
    assert client.decisions == [("Write", "allow"), ("Write", "deny"), ("Bash", "allow")]
    opts = client.options
    assert opts.cwd == str(ws.resolve()) and opts.setting_sources == [] and opts.session_id == sid
    assert "Bash" in opts.tools and "WebFetch" not in opts.tools
    assert opts.env["DATABASE_URL"] == "" and opts.env["ADMIN_TOKEN"] == ""
    assert "fix" in client.prompt
    perm = next(e for e in events if e["type"] == "permission_request")
    assert perm["tool"] == "Bash" and perm["risk"] == "high"
    usage = next(e for e in events if e["type"] == "usage")
    assert usage == {**usage, "model": "claude-test", "input_tokens": 15, "output_tokens": 7,
                     "cache_read_tokens": 50, "estimated_cost": 0.01, "source_accuracy": "reported"}
    assert events[-1]["type"] == "done"


def test_claude_hears_the_owner_between_two_steps_and_before_it_ends(fake_claude):
    """ADR-266. The real CLI passes both hooks' text on to the model (seen with the bundled CLI and a fake API)."""
    sdk, Client, created, ws = fake_claude
    adapter = ClaudeCodeAdapter({})
    given = []

    async def step(client, words, hook):
        if words:
            await adapter.say(sid[0], words)
        [matcher] = client.options.hooks[hook]
        given.append(await matcher.hooks[0]({}, None, None))

    sid = []
    Client.script = [
        lambda c: step(c, [{"id": 5, "text": "按钮改成绿色"}], "PostToolUse"), lambda c: step(c, [], "PostToolUse"),
        lambda c: step(c, [{"id": 6, "text": "标题改短"}], "Stop"), lambda c: step(c, [], "Stop"), _result(sdk)]

    async def go():
        sid.append(await adapter.start_run(run_id="1", role="developer", workspace=str(ws), instructions="dev",
                                           context={"task": {"id": 1, "title": "t"}}))
        return await collect(adapter, sid[0])

    events = run(go())
    assert "按钮改成绿色" in given[0]["hookSpecificOutput"]["additionalContext"] and given[1] == {}   # once
    assert given[2]["decision"] == "block" and "标题改短" in given[2]["reason"] and given[3] == {}
    assert [e["ids"] for e in events if e["type"] == "owner_words_read"] == [[5], [6]]


def test_claude_reviewer_structured_output_and_read_only(fake_claude):
    sdk, Client, created, ws = fake_claude
    verdict = {"verdict": "pass", "summary": "ok", "findings": []}
    Client.script = [("ask", "Bash", {"command": "ls"}), _result(sdk, structured_output=verdict)]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="2", role="reviewer", workspace=str(ws), instructions="review",
                                      context={"task": {"id": 1}, "diff": "+a", "test_result": {"passed": True}})
        return await collect(adapter, sid)

    events = run(go())
    client = created[0]
    assert client.options.tools == ["Read", "Glob", "Grep"]
    assert client.options.output_format["type"] == "json_schema"
    assert client.options.sandbox is None
    assert client.decisions == [("Bash", "deny")]
    assert next(e for e in events if e["type"] == "review.result")["verdict"] == "pass"


def test_claude_error_result_raises(fake_claude):
    sdk, Client, created, ws = fake_claude
    Client.script = [_result(sdk, is_error=True, subtype="error_max_turns", result=None, errors=["too many turns"])]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="3", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1}})
        return await collect(adapter, sid)

    with pytest.raises(AdapterError, match="error_max_turns"):
        run(go())


def test_claude_cancel_interrupts(fake_claude):
    sdk, Client, created, ws = fake_claude

    async def wait_forever(client):
        while not client.interrupted:
            await asyncio.sleep(0.05)
        return _result(sdk, subtype="error_during_execution", is_error=True)

    Client.script = [wait_forever]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="4", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1}})
        consumer = asyncio.create_task(collect(adapter, sid))
        await asyncio.sleep(0.2)
        await adapter.cancel_run(sid)
        return await consumer

    events = run(go())
    assert created[0].interrupted and events[-1]["type"] == "done"


def test_claude_stopped_while_the_cli_starts_asks_nothing(fake_claude):
    """Found on the real CLI (ADR-258): the stop came before the connection, and the model was asked all the same."""
    sdk, Client, created, ws = fake_claude

    class Slow(Client):
        async def connect(self):
            created.append(self)
            await asyncio.sleep(0.3)

        async def interrupt(self):
            raise RuntimeError("Not connected. Call connect() first.")

        async def query(self, prompt):
            self.asked = True

    sdk.ClaudeSDKClient = Slow
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="4", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1}})
        consumer = asyncio.create_task(collect(adapter, sid))
        await asyncio.sleep(0.05)
        await asyncio.wait_for(adapter.cancel_run(sid), 5)
        await asyncio.wait_for(consumer, 5)

    run(go())
    assert created and not any(getattr(c, "asked", False) for c in created)


def test_claude_interrupt_that_came_too_early_is_repeated(fake_claude):
    """The CLI answers an interrupt before the turn begins with yes and then does nothing."""
    sdk, Client, created, ws = fake_claude
    heard = []

    async def second_time_only(client):
        while len(heard) < 2:
            await asyncio.sleep(0.02)
        return _result(sdk, subtype="error_during_execution", is_error=True)

    async def interrupt(self):
        heard.append(1)

    Client.interrupt = interrupt
    Client.script = [second_time_only]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="4", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1}})
        consumer = asyncio.create_task(collect(adapter, sid))
        await asyncio.sleep(0.1)
        await asyncio.wait_for(adapter.cancel_run(sid), 5)
        await asyncio.wait_for(consumer, 5)

    run(go())
    assert len(heard) == 2


def test_claude_that_never_hears_the_stop_is_ended(fake_claude, monkeypatch):
    sdk, Client, created, ws = fake_claude
    monkeypatch.setattr("app.adapters.claude.INTERRUPT_WAITS", (0.05, 0.05))
    closed = []

    async def deaf(client):
        await asyncio.sleep(60)

    async def disconnect(self):
        closed.append(1)

    Client.disconnect = disconnect
    Client.script = [deaf]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="4", role="developer", workspace=str(ws), instructions="dev",
                                      context={"task": {"id": 1}})
        consumer = asyncio.create_task(collect(adapter, sid))
        await asyncio.sleep(0.1)
        await asyncio.wait_for(adapter.cancel_run(sid), 5)
        await asyncio.wait_for(consumer, 5)

    run(go())
    assert closed


def test_claude_health_reports_missing_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    h = run(ClaudeCodeAdapter().check_health())
    assert h["status"] == "unhealthy" and "no credentials" in h["detail"]
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    h = run(ClaudeCodeAdapter().check_health())
    assert h["status"] == "healthy" and "CLAUDE_CODE_OAUTH_TOKEN" in h["detail"] and "x" not in h["detail"].split()


# --------------------------------------------------------------------------- claude (real CLI, opt-in)

REAL_CLAUDE = os.environ.get("AIOPS_REAL_CLAUDE") == "1"


@pytest.mark.skipif(not REAL_CLAUDE, reason="set AIOPS_REAL_CLAUDE=1 to run against real Claude Code (costs tokens)")
def test_real_claude_develop_then_review(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    config = {"assume_authenticated": os.environ.get("AIOPS_CLAUDE_ASSUME_AUTH") == "1",
              "model": os.environ.get("AIOPS_CLAUDE_MODEL", "claude-haiku-5-5"), "max_turns": 12}
    adapter = ClaudeCodeAdapter(config)
    assert run(adapter.check_health())["status"] == "healthy"

    async def develop():
        sid = await adapter.start_run(run_id="1", role="developer", workspace=str(ws), 
                                      instructions="You are the DEVELOPER.",
                                      context={"task": {"id": 1, "title": "Add sub", "description":
                                                        "Add sub(a, b) returning a - b to calc.py.",
                                                        "acceptance_criteria": ["sub(3, 1) == 2"]}})
        return await collect(adapter, sid, lambda ev: {"approved": False, "reason": "not needed"})

    events = run(develop(), timeout=300)
    assert "def sub" in (ws / "calc.py").read_text()
    assert any(e["type"] == "usage" and e["input_tokens"] for e in events)

    review_ws = tmp_path / "snapshot"
    shutil.copytree(ws, review_ws)
    adapter2 = ClaudeCodeAdapter(config)

    async def review():
        task = {"id": 1, "title": "Add sub", "acceptance_criteria": ["sub(3, 1) == 2"]}
        sid = await adapter2.start_run(run_id="2", role="reviewer", workspace=str(review_ws),
                                       instructions="You are the REVIEWER.",
                                       context={"task": task,
                                                "commit_sha": "abc", "diff": "+def sub(a, b):\n+    return a - b\n",
                                                "test_result": {"passed": True, "output": "1 passed"}})
        return await collect(adapter2, sid)

    events = run(review(), timeout=300)
    verdict = next(e for e in events if e["type"] == "review.result")
    assert verdict["verdict"] in ("pass", "changes_requested", "blocked")


def test_codex_brainstorm_answer_gets_web_search(fake_codex):
    """ADR-199: a brainstorm answer runs read-only with Codex's web search on; a reviewer does not get it."""
    make, transcript, ws = fake_codex
    adapter = make("answerer")

    async def go():
        sid = await adapter.start_run(run_id="4", role="answerer", workspace=str(ws), instructions="discuss",
                                      context={"history": [{"who": "owner", "text": "https://x.io ?"}], "web": True})
        return await collect(adapter, sid)

    events = run(go())
    start = next(t["data"]["params"] for t in transcript()
                 if t["kind"] == "in" and t["data"].get("method") == "thread/start")
    assert start["sandbox"] == "read-only" and start["config"] == {"web_search": "live"}
    assert any(e["type"] == "tool_call" and e["tool"] == "web_search" for e in events)
    assert next(e for e in events if e["type"] == "answer.result")["reply"].startswith("读了页面")
    _no_violations(transcript)


def test_codex_reviewer_has_no_web_search(fake_codex):
    make, transcript, ws = fake_codex
    adapter = make("reviewer")

    async def go():
        sid = await adapter.start_run(run_id="5", role="reviewer", workspace=str(ws), instructions="review",
                                      context={"task": {"id": 1, "title": "t"}, "diff": "+x", "commit_sha": "abc",
                                               "test_result": {"passed": True, "output": ""}, "web": True})
        return await collect(adapter, sid)

    run(go())
    start = next(t["data"]["params"] for t in transcript()
                 if t["kind"] == "in" and t["data"].get("method") == "thread/start")
    assert "config" not in start


def test_claude_brainstorm_answer_may_use_the_web(fake_claude):
    """ADR-199: WebFetch / WebSearch for a brainstorm answer; still no shell or writes."""
    sdk, Client, created, ws = fake_claude
    answer = {"reply": "ok", "intent": "chat", "plan": [], "suggested_task": ""}
    Client.script = [("ask", "WebFetch", {"url": "https://justvugg.github.io/colibri/"}),
                     ("ask", "WebSearch", {"query": "colibri gguf"}), ("ask", "Bash", {"command": "ls"}),
                     _result(sdk, structured_output=answer)]
    adapter = ClaudeCodeAdapter()

    async def go():
        sid = await adapter.start_run(run_id="6", role="answerer", workspace=str(ws), instructions="discuss",
                                      context={"history": [], "web": True})
        return await collect(adapter, sid)

    run(go())
    client = created[0]
    assert client.options.tools == ["Read", "Glob", "Grep", "WebFetch", "WebSearch"]
    assert client.decisions == [("WebFetch", "allow"), ("WebSearch", "allow"), ("Bash", "deny")]
    # an ordinary answer (指令与回答) stays without the web
    created.clear()
    Client.script = [("ask", "WebFetch", {"url": "https://x.io"}), _result(sdk, structured_output=answer)]

    async def go2():
        sid = await adapter.start_run(run_id="7", role="answerer", workspace=str(ws), instructions="answer",
                                      context={"history": []})
        return await collect(adapter, sid)

    run(go2())
    assert created[0].options.tools == ["Read", "Glob", "Grep"] and created[0].decisions == [("WebFetch", "deny")]
