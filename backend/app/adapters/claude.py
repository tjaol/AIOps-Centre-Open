"""Real Claude Code adapter, built on the official Claude Agent SDK for Python (spec §8.1).

Verified against claude-agent-sdk 0.2.189 (first written for 0.2.174) (bundles Claude Code CLI 2.1.x). APIs used:
  ClaudeSDKClient(options).connect() / query() / receive_response() / interrupt() / disconnect()
  ClaudeAgentOptions: cwd, tools, setting_sources=[], permission_mode="default", can_use_tool,
                      sandbox, output_format (json_schema), session_id, resume, model, effort, max_turns, env
  Messages: SystemMessage(init), AssistantMessage(TextBlock/ToolUseBlock), ResultMessage

Developer runs: their own git worktree as cwd; file edits inside the worktree are allowed by the
platform policy; Bash runs inside Claude Code's OS sandbox (no network) when bubblewrap is
available, otherwise every non-allowlisted command becomes a human tool approval.
Reviewer runs: a separate session in a read-only snapshot of the reviewed commit, read-only tools
only, and the verdict returned as structured output.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from app.adapters._cli import cli_version
from app.adapters._session import RunSession, short
from app.adapters.base import AdapterError, AdapterNotAvailable, budget_input, provider_error
from app.adapters.policy import chat_mode_decision, decide
from app.adapters.prompts import (
    CHAT_ROLE,
    CHAT_ROLES,
    CHAT_WORK_ROLE,
    PLATFORM_RULES,
    STRUCTURED_ROLES,
    parse_chat_reply,
    prompt_for,
)

DEVELOPER_TOOLS = ["Read", "Glob", "Grep", "Edit", "MultiEdit", "Write", "Bash", "TodoWrite"]
REVIEWER_TOOLS = ["Read", "Glob", "Grep"]
INTERRUPT_WAITS = (0.5, 1, 1, 2, 3, 5, 5)   # seconds after each interrupt; then the CLI is ended
WEB_TOOLS = ["WebFetch", "WebSearch"]   # ADR-199: brainstorm answers only
CREDENTIAL_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# Platform secrets that must never reach an agent process (the SDK inherits os.environ).
SECRET_ENV = ("DATABASE_URL", "TEST_DATABASE_URL", "ADMIN_TOKEN", "POSTGRES_PASSWORD",
              "OPENAI_API_KEY", "CODEX_API_KEY", "NOTIFY_WEBHOOK_URL", "OBSERVER_TOKEN", "GITHUB_TOKEN",
              "LOCAL_LLM_API_KEY")


def _sdk() -> Any:
    try:
        import claude_agent_sdk
    except ImportError as exc:  # pragma: no cover - the worker image installs it
        raise AdapterNotAvailable("claude-agent-sdk is not installed in the worker") from exc
    return claude_agent_sdk


def sandbox_available() -> bool:
    """Claude Code's Linux sandbox needs bubblewrap and socat on PATH."""
    return bool(shutil.which("bwrap") and shutil.which("socat"))


# ADR-061: more than one Claude account ("A window", "B window"). An agent's config_json.credential_env
# names the variable that holds *its* credential, e.g. CLAUDE_CODE_OAUTH_TOKEN_B; the CLI receives it
# under the standard name. config_json.config_dir points the CLI at a separate login folder instead.
ACCOUNT_ENV_RE = re.compile(r"^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY)(_[A-Z0-9]{1,16})?$")


def other_account_env(name: str) -> bool:
    """A per-account credential variable (CLAUDE_CODE_OAUTH_TOKEN_B, ...). Never passed to any agent as is."""
    m = ACCOUNT_ENV_RE.match(name)
    return bool(m and m.group(2))


def account_env(config: dict[str, Any]) -> dict[str, str]:
    """Environment overrides that give this agent its own Claude account and hide every other one."""
    env = {name: "" for name in os.environ if other_account_env(name)}
    chosen = str(config.get("credential_env") or "")
    if chosen:
        m = ACCOUNT_ENV_RE.match(chosen)
        if not m:
            raise AdapterNotAvailable(f"credential_env {chosen!r} is not a Claude credential variable name")
        for name in CREDENTIAL_ENV:
            env[name] = ""
        env[m.group(1)] = os.environ.get(chosen, "")
    if config.get("config_dir"):
        env["CLAUDE_CONFIG_DIR"] = str(config["config_dir"])
    return env


def credentials_present(config: dict[str, Any]) -> str:
    """Return how Claude Code will authenticate, or "" when nothing is configured. Never reads values."""
    chosen = str(config.get("credential_env") or "")
    config_dir = str(config.get("config_dir") or "")
    if chosen and ACCOUNT_ENV_RE.match(chosen) and os.environ.get(chosen):
        return f"env {chosen}"
    if config_dir and (Path(config_dir) / ".credentials.json").exists():
        return f"{config_dir}/.credentials.json"
    if chosen or config_dir:
        # This agent is tied to its own account: never fall back to the default (A) login.
        return "assumed by agent config (assume_authenticated)" if config.get("assume_authenticated") else ""
    for name in CREDENTIAL_ENV:
        if os.environ.get(name):
            return f"env {name}"
    if (Path(os.environ.get("HOME", "/nonexistent")) / ".claude" / ".credentials.json").exists():
        return "~/.claude/.credentials.json"
    if config.get("assume_authenticated"):
        return "assumed by agent config (assume_authenticated)"
    return ""


def rate_limit_payload(info: Any) -> dict[str, Any]:
    """ADR-220: the SDK's RateLimitInfo (claude-agent-sdk 0.2.189: status, resets_at in Unix seconds,
    rate_limit_type five_hour / seven_day / seven_day_opus / ..., utilization 0..1 when the server says) as a
    platform event; services/quota.py keeps it as the account's latest reading."""
    return {"type": "rate_limit", "status": str(getattr(info, "status", "") or ""),
            "resets_at": getattr(info, "resets_at", None), "window": getattr(info, "rate_limit_type", None) or "",
            "utilization": getattr(info, "utilization", None)}


TOOL_OUT_CHARS = 1500


def tool_results(msg: Any) -> list[dict[str, Any]]:
    """ADR-223: the tool results in a user message (what Read / Grep / Bash gave back), shortened, for the chat's
    tool rows. Claude Code sends them as ToolResultBlock(tool_use_id, content, is_error)."""
    content = getattr(msg, "content", None)
    if not isinstance(content, list):
        return []
    out = []
    for block in content:
        use_id = getattr(block, "tool_use_id", None)
        if not use_id:
            continue
        body = getattr(block, "content", None)
        if isinstance(body, list):   # [{"type": "text", "text": ...}, {"type": "image", ...}]
            body = "\n".join(str(x.get("text") or "") if isinstance(x, dict) else str(x) for x in body)
        text = str(body or "")
        out.append({"type": "tool_result", "id": str(use_id), "error": bool(getattr(block, "is_error", False)),
                    "text": text[:TOOL_OUT_CHARS] + ("…" if len(text) > TOOL_OUT_CHARS else "")})
    return out


def chat_delta(msg: Any) -> str:
    """The text of a streamed text delta of the agent's own answer (ADR-222); "" for anything else (thinking,
    tool input, a subagent's text)."""
    if getattr(msg, "parent_tool_use_id", None):
        return ""
    event = getattr(msg, "event", None) or {}
    if event.get("type") != "content_block_delta":
        return ""
    delta = event.get("delta") or {}
    return str(delta.get("text") or "") if delta.get("type") == "text_delta" else ""


def usage_rows(lines: list[str]) -> list[dict[str, Any]]:
    """ADR-220: the plan's usage rows from `claude -p /usage --output-format stream-json` output: the message
    that carries `usage_report` (Claude Code 2.1.3xx; see SDKUsageReport in the Agent SDK reference):
    rate_limits.limits = [{kind: session | weekly_all | weekly_scoped, percent 0-100, resets_at ISO, scope}].
    [] when no line has them (older CLI, or a login that cannot read its usage)."""
    import json

    for line in lines:
        line = line.strip()
        if not line.startswith("{") or "usage_report" not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        report = obj.get("usage_report") or (obj.get("message") or {}).get("usage_report") or {}
        limits = ((report.get("rate_limits") or {}).get("limits")) if isinstance(report, dict) else None
        if not isinstance(limits, list):
            continue
        rows = []
        for row in limits:
            if not isinstance(row, dict) or not isinstance(row.get("percent"), int | float):
                continue
            kind = str(row.get("kind") or "")
            scope = (row.get("scope") or {}).get("model") or {} if kind == "weekly_scoped" else {}
            model = str(scope.get("display_name") or "") if isinstance(scope, dict) else ""
            rows.append({"kind": f"seven_day_{model.split()[0].lower()}" if model else kind,
                         "percent": float(row["percent"]), "resets_at": row.get("resets_at"),
                         "severity": str(row.get("severity") or "")})
        return rows
    return []


class ClaudeCodeAdapter:
    name = "claude_code"
    supports_chat = True   # ADR-222: streams a plain-text answer and resumes the conversation's session

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self._sessions: dict[str, RunSession] = {}
        self._clients: dict[str, Any] = {}

    # ------------------------------------------------------------------ health
    def _cli_path(self) -> str | None:
        explicit = self.config.get("cli_path") or os.environ.get("CLAUDE_CLI_PATH")
        if explicit:
            return str(explicit)
        try:
            import claude_agent_sdk

            bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
            if bundled.exists():
                return str(bundled)
        except ImportError:
            pass
        return shutil.which("claude")

    async def check_health(self) -> dict[str, Any]:
        try:
            sdk = _sdk()
        except AdapterNotAvailable as exc:
            return {"status": "unhealthy", "detail": str(exc)}
        cli = self._cli_path()
        if not cli:
            return {"status": "unhealthy", "detail": "Claude Code CLI not found (bundled CLI missing)"}
        info = await cli_version(cli)
        if info["status"] != "installed":
            return {"status": "unhealthy", "detail": info["detail"]}
        auth = credentials_present(self.config)
        sandbox = "bash sandbox on" if sandbox_available() else "bash sandbox unavailable: commands need approval"
        detail = f"claude-agent-sdk {sdk.__version__}; CLI {info['detail']}; {sandbox}"
        if not auth:
            want = self.config.get("credential_env") or self.config.get("config_dir") or "CLAUDE_CODE_OAUTH_TOKEN"
            return {"status": "unhealthy", "version": info["detail"],
                    "detail": f"{detail}; no credentials (set {want}, see docs/real-agents.md)"}
        return {"status": "healthy", "version": info["detail"], "detail": f"{detail}; auth via {auth}"}

    async def list_models(self) -> list[dict[str, Any]]:
        """ADR-215: the models this agent's own account can use, as Claude Code itself lists them (the same list
        as /model in the CLI). Opens a session and closes it without sending a prompt, so it uses no tokens.
        Verified with claude-agent-sdk 0.2.172 / 0.2.189: ClaudeSDKClient.get_server_info()["models"] is
        [{"value", "resolvedModel", "displayName", "description", "supportedEffortLevels", ...}]."""
        sdk = _sdk()
        env = {name: "" for name in SECRET_ENV}
        env.update(account_env(self.config))
        kwargs: dict[str, Any] = {"setting_sources": [], "env": env}
        if self._cli_path():
            kwargs["cli_path"] = self._cli_path()
        client = sdk.ClaudeSDKClient(options=sdk.ClaudeAgentOptions(**kwargs))
        await client.connect()
        try:
            info = await client.get_server_info()
        finally:
            await client.disconnect()
        # ADR-263: the plan's name only (the answer can also hold the account's e-mail, which is not kept). A login
        # by CLAUDE_CODE_OAUTH_TOKEN reports no plan: the owner says it then (config_json.plan).
        self.plan = str(((info or {}).get("account") or {}).get("subscriptionType") or "")
        out = []
        for m in (info or {}).get("models") or []:
            if not isinstance(m, dict) or not m.get("value"):
                continue
            out.append({"value": str(m["value"]), "name": str(m.get("displayName") or m["value"]),
                        "description": str(m.get("description") or ""),
                        "resolved": str(m.get("resolvedModel") or ""),
                        "efforts": [str(e) for e in m.get("supportedEffortLevels") or []],
                        "is_default": str(m["value"]) == "default"})
        return out

    async def read_usage(self) -> list[dict[str, Any]]:
        """ADR-220: this account's plan usage, as `/usage` shows it. /usage is a local command of the CLI: it reads
        the usage from claude.ai and sends no prompt to the model. Runs the CLI itself (not through the SDK) because
        the SDK's message parser drops the structured `usage_report`."""
        cli = self._cli_path()
        if not cli:
            raise AdapterNotAvailable("Claude Code CLI not found")
        env = dict(os.environ)
        env.update({name: "" for name in SECRET_ENV})
        env.update(account_env(self.config))
        env = {k: v for k, v in env.items() if v != ""}   # blanked = not passed at all
        proc = await asyncio.create_subprocess_exec(
            cli, "-p", "/usage", "--output-format", "stream-json", "--verbose", "--setting-sources", "",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=tempfile.gettempdir(), env=env)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=40)
        except TimeoutError:
            proc.kill()
            raise
        rows = usage_rows(out.decode("utf-8", "replace").splitlines())
        if not rows and proc.returncode:
            raise AdapterError(f"claude /usage exited with {proc.returncode}: {err.decode('utf-8', 'replace')[-300:]}")
        return rows

    # ------------------------------------------------------------------ options
    def _options(self, sess: RunSession, *, resume: str | None = None, session_id: str | None = None) -> Any:
        sdk = _sdk()

        async def can_use_tool(tool: str, tool_input: dict[str, Any], ctx: Any) -> Any:
            d = decide(tool, tool_input, role="developer" if sess.role == CHAT_WORK_ROLE else sess.role,
                       workspace=sess.workspace, network_allowlist=sess.network_allowlist, web=sess.web)
            if sess.role == CHAT_WORK_ROLE:
                d = chat_mode_decision(d, tool, tool_input, sess.mode)
            if d.action == "ask":
                if sess.cancelled:
                    return sdk.PermissionResultDeny(message="run cancelled", interrupt=True)
                answer = await sess.ask(tool=tool, tool_input=tool_input, reason=d.reason, risk=d.risk)
                if answer.get("approved"):
                    sess.emit({"type": "tool_decision", "tool": tool, "decision": "approved_by_human"})
                    return sdk.PermissionResultAllow()
                msg = answer.get("reason") or "denied by the human reviewer"
                sess.emit({"type": "tool_decision", "tool": tool, "decision": "denied_by_human", "reason": msg})
                return sdk.PermissionResultDeny(message=f"Denied by the platform operator: {msg}")
            sess.emit({"type": "tool_decision", "tool": tool, "decision": d.action, "reason": d.reason})
            if d.action == "allow":
                return sdk.PermissionResultAllow()
            return sdk.PermissionResultDeny(message=f"Blocked by platform policy: {d.reason}")

        async def after_tool(_input: Any, _tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            """ADR-266: what the owner said meanwhile goes to the agent with the result of its current step."""
            words = sess.take_words()
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": words}} if words else {}

        async def before_end(_input: Any, _tool_use_id: str | None, _ctx: Any) -> dict[str, Any]:
            """... and what came after the last step makes it go on instead of finishing without it."""
            words = "" if sess.cancelled else sess.take_words()
            return {"decision": "block", "reason": words} if words else {}

        chat = sess.role in CHAT_ROLES   # ADR-222: plain streamed text, the conversation's own session
        # ADR-250: a chat answer only searches. It knows the platform's state and may read a stranger's web page, so
        # it must not open an address such a page tells it to.
        web_tools = [] if not sess.web else ["WebSearch"] if chat else WEB_TOOLS
        # read-only roles (reviewer, planner, answerer, chat); ADR-224: chat_work edits and runs like a developer
        reviewer = sess.role in STRUCTURED_ROLES or sess.role == CHAT_ROLE
        env = {name: "" for name in SECRET_ENV}
        env.update(account_env(self.config))
        kwargs: dict[str, Any] = {
            "cwd": sess.workspace,
            "tools": (REVIEWER_TOOLS + web_tools) if reviewer else DEVELOPER_TOOLS,
            # Config isolation: ignore ~/.claude settings and the repository's .claude settings.
            "setting_sources": [],
            "permission_mode": "default",
            "can_use_tool": can_use_tool,
            "system_prompt": {"type": "preset", "preset": "claude_code", "append": PLATFORM_RULES},
            "max_turns": int(self.config.get("max_turns", 30 if reviewer else 80)),
            "env": env,
        }
        if not reviewer:
            kwargs["hooks"] = {"PostToolUse": [sdk.HookMatcher(hooks=[after_tool])],
                               "Stop": [sdk.HookMatcher(hooks=[before_end])]}
        if self.config.get("model"):
            kwargs["model"] = str(self.config["model"])
        if self.config.get("effort"):
            # ADR-200: thinking effort (CLI --effort). The env var too: it is the highest-ranked source in
            # Claude Code, so a CLAUDE_CODE_EFFORT_LEVEL inherited from the host cannot override the setting.
            kwargs["effort"] = str(self.config["effort"])
            env["CLAUDE_CODE_EFFORT_LEVEL"] = str(self.config["effort"])
        if self.config.get("max_budget_usd"):
            kwargs["max_budget_usd"] = float(self.config["max_budget_usd"])
        if self._cli_path():
            kwargs["cli_path"] = self._cli_path()
        if chat:
            kwargs["include_partial_messages"] = True   # text deltas, so the page shows the answer as it is written
        elif reviewer:
            kwargs["output_format"] = {"type": "json_schema", "schema": STRUCTURED_ROLES[sess.role][0]}
        if not reviewer and self.config.get("sandbox", True) and sandbox_available():
            kwargs["sandbox"] = {
                "enabled": True,
                # ADR-224: in the chat's manual mode every command waits for the owner, sandboxed or not
                "autoAllowBashIfSandboxed": not (sess.role == CHAT_WORK_ROLE and sess.mode == "manual"),
                "allowUnsandboxedCommands": False,
                # Never fall back to running the shell unconfined if bubblewrap cannot start.
                "failIfUnavailable": True,
                # ADR-027: only the admin's allowlist; every other host is refused (policy.decide).
                "network": {"allowedDomains": list(sess.network_allowlist)},
            }
        if resume:
            kwargs["resume"] = resume
        elif session_id:
            kwargs["session_id"] = session_id
        return sdk.ClaudeAgentOptions(**kwargs)

    # ------------------------------------------------------------------ run
    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str:
        if not workspace or not Path(workspace).is_dir():
            raise AdapterError(f"workspace does not exist: {workspace!r}")
        sess = RunSession(run_id=run_id, role=role, workspace=str(Path(workspace).resolve()))
        sess.mode = str(context.get("chat_mode") or "")
        if role in ("developer", CHAT_WORK_ROLE):
            sess.network_allowlist = [str(d) for d in context.get("network_allowlist") or []]
        sess.web = role in ("answerer", CHAT_ROLE) and bool(context.get("web"))
        prompt = prompt_for(role, instructions, context)
        resume = str(context.get("resume_session") or "") if role in CHAT_ROLES else ""
        if resume:   # ADR-222: the conversation's own Claude session, so the agent remembers what was said
            await self._launch(sess, resume, self._options(sess, resume=resume), prompt)
            return resume
        # We choose the Claude session id up front so the platform can record it before the run starts.
        session_id = str(uuid.uuid4())
        await self._launch(sess, session_id, self._options(sess, session_id=session_id), prompt)
        return session_id

    async def _launch(self, sess: RunSession, session_id: str, options: Any, prompt: str) -> None:
        sdk = _sdk()
        client = sdk.ClaudeSDKClient(options=options)
        self._sessions[session_id] = sess
        self._clients[session_id] = client
        sess.finished = False
        sess.task = asyncio.create_task(self._pump(sess, client, prompt))

    async def _pump(self, sess: RunSession, client: Any, prompt: str) -> None:
        sdk = _sdk()
        model = "unknown"
        rate_event = getattr(sdk, "RateLimitEvent", None)
        stream_event = getattr(sdk, "StreamEvent", None)
        try:
            await client.connect()
            if sess.cancelled:   # stopped while the CLI was starting: ask the model nothing
                return
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, sdk.SystemMessage):
                    if msg.subtype == "init":
                        model = str(msg.data.get("model") or model)
                        sess.emit({"type": "message", "text": f"session started (model {model})",
                                   "model": model, "tools": msg.data.get("tools")})
                elif isinstance(msg, sdk.AssistantMessage):
                    model = msg.model or model
                    for block in msg.content:
                        if isinstance(block, sdk.TextBlock) and block.text.strip():
                            sess.emit({"type": "message", "text": short(block.text)})
                        elif isinstance(block, sdk.ToolUseBlock):
                            sess.emit({"type": "tool_call", "tool": block.name, "args": short(block.input),
                                       "id": str(getattr(block, "id", "") or "")})
                            path = (block.input or {}).get("file_path")
                            if block.name in ("Edit", "MultiEdit", "Write", "NotebookEdit") and path:
                                sess.emit({"type": "file_changed", "path": str(path), "change": block.name})
                elif isinstance(msg, sdk.UserMessage) and sess.role in CHAT_ROLES:
                    for out in tool_results(msg):   # ADR-223: what each tool gave back, shown under its row
                        sess.emit(out)
                elif isinstance(msg, sdk.ResultMessage):
                    self._on_result(sess, msg, model)
                elif stream_event is not None and isinstance(msg, stream_event):
                    delta = chat_delta(msg)
                    if delta:
                        sess.emit({"type": "text_delta", "text": delta})
                elif rate_event is not None and isinstance(msg, rate_event):
                    sess.emit(rate_limit_payload(msg.rate_limit_info))   # ADR-220
        except Exception as exc:  # noqa: BLE001 - surface every SDK/CLI failure as an agent error
            if not sess.cancelled:
                sess.fail(AdapterError(f"{type(exc).__name__}: {exc}"))
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            sess.done()

    def _on_result(self, sess: RunSession, msg: Any, model: str) -> None:
        usage = msg.usage or {}
        input_tokens = cache_read = None
        if "input_tokens" in usage:
            cache_read = int(usage.get("cache_read_input_tokens") or 0)
            input_tokens = budget_input(int(usage.get("input_tokens") or 0),
                                        int(usage.get("cache_creation_input_tokens") or 0), cache_read)
        sess.emit({
            "type": "usage", "model": model,
            "input_tokens": input_tokens, "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": cache_read,
            # Claude Code computes this from list prices; with a subscription login it is not a bill.
            "estimated_cost": msg.total_cost_usd,
            "source_accuracy": "reported" if usage else "unknown",
            "num_turns": msg.num_turns, "duration_ms": msg.duration_ms,
        })
        if sess.cancelled:
            sess.emit({"type": "message", "text": "run interrupted by the platform"})
            return
        if msg.is_error:
            reason = "; ".join(str(e) for e in (msg.errors or [])) or str(msg.result or msg.subtype)
            sess.fail(provider_error(f"Claude Code run ended with {msg.subtype}", reason))
            return
        if sess.role in CHAT_ROLES:
            try:
                sess.emit({"type": "session", "session_id": str(getattr(msg, "session_id", "") or "")})
                sess.emit(parse_chat_reply(msg.result))
            except AdapterError as exc:
                sess.fail(exc)
            return
        if sess.role in STRUCTURED_ROLES:
            raw = msg.structured_output if msg.structured_output is not None else msg.result
            try:
                sess.emit(STRUCTURED_ROLES[sess.role][2](raw))
            except AdapterError as exc:
                sess.fail(exc)

    async def stream_events(self, session_id: str):  # type: ignore[no-untyped-def]
        sess = self._sessions.get(session_id)
        if sess is None:
            raise AdapterError(f"unknown session {session_id}")
        async for event in sess.events():
            yield event

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None:
        sess = self._sessions.get(session_id)
        if sess is None:
            raise AdapterError(f"unknown session {session_id}")
        sess.resolve(request_id, decision)

    async def say(self, session_id: str, words: list[dict[str, Any]]) -> None:
        """ADR-266: the owner's words for a run that is at work. It reads them at its next step (see _options); an
        `owner_words_read` event says when it has."""
        sess = self._sessions.get(session_id)
        if sess is not None and not sess.finished:
            sess.words += words

    def permission_pending(self, session_id: str, request_id: str) -> bool:
        sess = self._sessions.get(session_id)
        return sess is not None and sess.is_pending(request_id)

    async def cancel_run(self, session_id: str) -> None:
        sess = self._sessions.get(session_id)
        client = self._clients.get(session_id)
        if sess is None or sess.finished:
            return
        sess.cancelled = True
        sess.deny_all_pending("run cancelled")
        # The CLI ignores an interrupt that comes before the turn has begun (and refuses one while it starts): asked
        # once, a stop in the first second waited 35 s and the model wrote on. So it is asked again until it ends.
        for wait in INTERRUPT_WAITS:
            if client is not None:
                try:
                    await asyncio.wait_for(client.interrupt(), timeout=5)
                except Exception:  # noqa: BLE001 - not connected yet, or the process is already gone
                    pass
            if sess.task is None:
                break
            await asyncio.wait({sess.task}, timeout=wait)
            if sess.task.done():
                break
        else:
            if sess.task is not None:
                sess.task.cancel()
                await asyncio.wait({sess.task}, timeout=10)   # its clean-up ends the CLI process
        sess.done()

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None:
        """Continue an earlier Claude session with a new prompt (same cwd as the original run).

        The platform's own recovery starts a new run instead (ADR-007); this is used to continue a
        conversation when the original worktree still exists."""
        sess = self._sessions.get(session_id)
        if sess is None:
            workspace = str(context.get("workspace") or "")
            if not workspace:
                raise AdapterError("resume needs context.workspace (the original run's cwd)")
            sess = RunSession(run_id=str(context.get("run_id", "")), role=str(context.get("role", "developer")),
                              workspace=str(Path(workspace).resolve()))
            if sess.role == "developer":
                sess.network_allowlist = [str(d) for d in context.get("network_allowlist") or []]
        sess.queue = asyncio.Queue()
        prompt = str(context.get("prompt") or "Continue.")
        await self._launch(sess, session_id, self._options(sess, resume=session_id), prompt)
