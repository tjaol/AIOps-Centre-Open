"""Real Codex adapter over `codex app-server` (JSON-RPC 2.0 over stdio, one JSON object per line).

Spec §8.2. Verified against @openai/codex 0.173.0 (first written for 0.166.0; 0.173.0 only adds methods and optional
fields); every method and field below exists in the protocol definition that version generates
(`codex app-server generate-json-schema`, tests/fixtures/). Methods used:

  client -> server  initialize, initialized (notification), account/read, account/rateLimits/read,
                    model/list, thread/start, thread/resume, turn/start, turn/steer, turn/interrupt
  server -> client  item/commandExecution/requestApproval, item/fileChange/requestApproval,
                    item/permissions/requestApproval, item/tool/requestUserInput,
                    mcpServer/elicitation/request, applyPatchApproval, execCommandApproval (legacy)
  notifications     item/completed, thread/tokenUsage/updated, turn/completed, error

Developer runs: thread in the run's worktree with sandbox "workspace-write" (Codex's own OS sandbox:
writes limited to the worktree, no network) and approvalPolicy "on-request"; anything that needs to
leave the sandbox comes back as an approval request, which the platform policy answers or turns into
a human tool approval. Reviewer runs: a separate app-server process and thread, sandbox "read-only",
approvalPolicy "never", and the verdict constrained by `outputSchema`.

Why not `review/start`: it returns free-form review text and reviews git state in the cwd, while the
platform needs the structured verdict/findings contract and a fixed, already-tested commit.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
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
    owner_words_prompt,
    parse_chat_reply,
    prompt_for,
)

CLIENT_INFO = {"name": "aiops_centre", "title": "AI Ops Centre", "version": "0.2.0"}
# Only these variables reach the Codex process; the platform's DB URL and admin token never do.
PASS_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
            "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")


def rate_limit_rows(result: Any) -> list[dict[str, Any]]:
    """ADR-235: `account/rateLimits/read` -> the rows services/quota.py stores. `rateLimits` is the account's main
    limit; its primary and secondary windows are told apart by their length, not by their place: a plan can have
    a weekly window alone, in either place."""
    snapshot = (result or {}).get("rateLimits") or {}
    rows = []
    for place, fallback in (("primary", "five_hour"), ("secondary", "seven_day")):
        w = snapshot.get(place)
        if not isinstance(w, dict) or not isinstance(w.get("usedPercent"), int | float):
            continue
        mins = w.get("windowDurationMins")
        if not mins:
            kind = fallback
        elif mins == 300:
            kind = "five_hour"
        elif mins == 10080:
            kind = "seven_day"
        else:
            kind = f"{round(mins / 1440)}d" if mins >= 1440 else f"{max(1, round(mins / 60))}h"
        rows.append({"kind": kind, "percent": float(w["usedPercent"]), "resets_at": w.get("resetsAt")})
    return rows


class RpcError(AdapterError):
    def __init__(self, method: str, error: dict[str, Any]) -> None:
        super().__init__(f"{method} failed: {error.get('message', error)}")
        self.error = error


class AppServer:
    """One `codex app-server` child process and its JSON-RPC connection."""

    def __init__(self, binary: str, codex_home: str, config_overrides: list[str]) -> None:
        self.binary = binary
        self.codex_home = codex_home
        self.config_overrides = config_overrides
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self.stderr_tail: list[str] = []
        self.on_notification: Any = None   # async (method, params) -> None
        self.on_request: Any = None        # async (method, params) -> result dict
        self.closed = asyncio.Event()
        self._handlers: set[asyncio.Task[None]] = set()

    def _env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
        env["HOME"] = os.environ.get("HOME", "/tmp")
        env["CODEX_HOME"] = self.codex_home
        return env

    async def start(self) -> dict[str, Any]:
        Path(self.codex_home).mkdir(parents=True, exist_ok=True)
        args = [self.binary, "app-server"]
        for item in self.config_overrides:
            args += ["-c", item]
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._env(), limit=16 * 1024 * 1024,
        )
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._read_stderr())
        result = await self.request("initialize", {"clientInfo": CLIENT_INFO, "capabilities": None}, timeout=30)
        await self.notify("initialized")
        return result

    async def _send(self, message: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        if self.proc.stdin.is_closing():
            raise AdapterError("codex app-server is not running")
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], timeout: float = 120) -> Any:
        self._next_id += 1
        rid = self._next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError as exc:
            raise AdapterError(f"{method}: no response from codex app-server in {timeout}s") from exc
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        await self._send(msg)

    async def _read(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
                    fut = self._pending.get(msg["id"])
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RpcError(f"request {msg['id']}", msg["error"]))
                        else:
                            fut.set_result(msg.get("result"))
                elif "id" in msg and "method" in msg:
                    handler = asyncio.create_task(self._answer(msg))
                    self._handlers.add(handler)  # keep a reference until it finishes
                    handler.add_done_callback(self._handlers.discard)
                elif "method" in msg and self.on_notification is not None:
                    await self.on_notification(msg["method"], msg.get("params") or {})
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(AdapterError("codex app-server exited: " + " | ".join(self.stderr_tail[-5:])))
            self.closed.set()

    async def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.stderr_tail = (self.stderr_tail + [line.decode(errors="ignore").strip()[:500]])[-20:]

    async def _answer(self, msg: dict[str, Any]) -> None:
        try:
            if self.on_request is None:
                raise LookupError(msg["method"])
            result = await self.on_request(msg["method"], msg.get("params") or {})
            await self._send({"id": msg["id"], "result": result})
        except LookupError:
            await self._send({"id": msg["id"], "error": {"code": -32601, "message": f"unsupported: {msg['method']}"}})
        except Exception as exc:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await self._send({"id": msg["id"], "error": {"code": -32603, "message": str(exc)[:500]}})

    async def close(self) -> None:
        if self.proc is None:
            return
        if self.proc.returncode is None:
            with contextlib.suppress(Exception):
                assert self.proc.stdin is not None
                self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        for task in (self._reader, self._stderr):
            if task is not None:
                task.cancel()


class _CodexRun:
    def __init__(self, sess: RunSession, server: AppServer) -> None:
        self.sess = sess
        self.server = server
        self.thread_id = ""
        self.turn_id = ""
        self.model = "unknown"
        self.last_message = ""
        self.usage: dict[str, Any] | None = None
        # ADR-250, a chat answer: the item whose text is being streamed, and the asides that are not the answer
        self.writing = ""
        self.asides: set[str] = set()
        self.edits: dict[str, list[str]] = {}   # ADR-267: the files of a change Codex asks about, by item id
        self.usage_turn = ""                  # the turn `usage` counts, and the thread's total before it
        self.usage_before: dict[str, int] = {}


class CodexAdapter:
    name = "codex"
    supports_chat = True         # ADR-250: streams a plain-text answer and resumes the conversation's thread
    supports_chat_work = True    # ADR-267: works in the conversation's worktree too, like Claude (ADR-224)

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self._runs: dict[str, _CodexRun] = {}

    # ------------------------------------------------------------------ setup
    def _binary(self) -> str | None:
        explicit = self.config.get("binary") or os.environ.get("CODEX_BIN")
        if explicit:
            return str(explicit) if Path(str(explicit)).exists() else shutil.which(str(explicit))
        return shutil.which("codex")

    def _codex_home(self) -> str:
        return str(self.config.get("codex_home") or os.environ.get("CODEX_HOME")
                   or Path(os.environ.get("HOME", "/tmp")) / ".codex")

    def _server(self) -> AppServer:
        binary = self._binary()
        if not binary:
            raise AdapterNotAvailable("`codex` CLI not found on the worker's PATH")
        overrides = [str(x) for x in self.config.get("config_overrides") or []]
        return AppServer(binary, self._codex_home(), overrides)

    async def check_health(self) -> dict[str, Any]:
        binary = self._binary()
        if not binary:
            return {"status": "unhealthy", "detail": "`codex` CLI not found on the worker's PATH"}
        info = await cli_version(binary)
        server = self._server()
        try:
            await server.start()
            account = await server.request("account/read", {}, timeout=30)
        except Exception as exc:  # noqa: BLE001
            return {"status": "unhealthy", "version": info["detail"], "detail": f"app-server failed: {exc}"}
        finally:
            await server.close()
        acct = (account or {}).get("account")
        if acct is None and (account or {}).get("requiresOpenaiAuth", True):
            return {"status": "unhealthy", "version": info["detail"],
                    "detail": f"{info['detail']}; not logged in "
                              "(run scripts/agent-login.sh codex, see docs/real-agents.md)"}
        kind = (acct or {}).get("type", "none")
        return {"status": "healthy", "version": info["detail"], "detail": f"{info['detail']}; auth: {kind}"}

    async def list_models(self) -> list[dict[str, Any]]:
        """ADR-215: the models this Codex login can use, from the app-server's own `model/list` (what the CLI's
        model picker shows). No thread is started, so it uses no tokens. Verified with codex-cli 0.173.0:
        {"data": [{"id", "model", "displayName", "description", "hidden", "isDefault",
        "supportedReasoningEfforts": [{"reasoningEffort"}], ...}], "nextCursor"}."""
        server = self._server()
        out: list[dict[str, Any]] = []
        try:
            await server.start()
            cursor: Any = None
            for _ in range(10):
                page = await server.request("model/list", {"cursor": cursor} if cursor else {}, timeout=30)
                for m in (page or {}).get("data") or []:
                    if not isinstance(m, dict) or m.get("hidden") or not (m.get("model") or m.get("id")):
                        continue
                    value = str(m.get("model") or m["id"])
                    out.append({"value": value, "name": str(m.get("displayName") or value),
                                "description": str(m.get("description") or ""), "resolved": value,
                                "efforts": [str(e["reasoningEffort"])
                                            for e in m.get("supportedReasoningEfforts") or []
                                            if isinstance(e, dict) and e.get("reasoningEffort")],
                                "is_default": bool(m.get("isDefault"))})
                cursor = (page or {}).get("nextCursor")
                if not cursor:
                    break
            try:   # ADR-263: the plan's name; an API key has none and is refused here
                limits = await server.request("account/rateLimits/read",
                                              {"excludeResetCreditDetails": True}, timeout=30)
                self.plan = str(((limits or {}).get("rateLimits") or {}).get("planType") or "")
            except AdapterError:
                self.plan = ""
        finally:
            await server.close()
        return out

    async def read_usage(self) -> list[dict[str, Any]]:
        """ADR-235: this account's plan windows (what the CLI's /status shows). No thread is started, so it uses
        no tokens. [] for a login without plan windows: codex-cli 0.173.0 refuses an API key with "chatgpt
        authentication required to read rate limits"."""
        server = self._server()
        try:
            await server.start()
            return rate_limit_rows(await server.request("account/rateLimits/read",
                                                        {"excludeResetCreditDetails": True}, timeout=30))
        except RpcError as exc:
            if "authentication required" in str(exc):
                return []
            raise
        finally:
            await server.close()

    # ------------------------------------------------------------------ run
    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str:
        if not workspace or not Path(workspace).is_dir():
            raise AdapterError(f"workspace does not exist: {workspace!r}")
        sess = RunSession(run_id=run_id, role=role, workspace=str(Path(workspace).resolve()))
        sess.mode = str(context.get("chat_mode") or "")
        server = self._server()
        run = _CodexRun(sess, server)
        self._wire(run)
        try:
            await server.start()
            chat = role in CHAT_ROLES
            reviewer = role in STRUCTURED_ROLES or role == CHAT_ROLE  # read-only roles (reviewer, planner, chat)
            # "untrusted" asks before every command that is not known to be harmless and before every file change:
            # the chat's 手动确认 (ADR-224); otherwise only what has to leave the sandbox is asked about.
            work = "untrusted" if role == CHAT_WORK_ROLE and sess.mode == "manual" else "on-request"
            params: dict[str, Any] = {
                "cwd": sess.workspace,
                "sandbox": "read-only" if reviewer else "workspace-write",
                "approvalPolicy": "never" if reviewer else work,
                "developerInstructions": PLATFORM_RULES,
                "ephemeral": reviewer and not chat,   # a chat goes on in the same thread
            }
            if role == "answerer" and context.get("web"):
                # ADR-199: a brainstorm answer may search the web (Codex's own hosted search tool; the
                # read-only sandbox still keeps the shell off the network)
                params["config"] = {"web_search": "live"}
            elif chat:
                # ADR-250: from OpenAI's index only. A chat answer knows the platform's state and may read a
                # stranger's web page, so it must not open an address such a page tells it to.
                params["config"] = {"web_search": "cached" if context.get("web") else "disabled"}
            if self.config.get("model"):
                params["model"] = str(self.config["model"])
            resume = str(context.get("resume_session") or "") if chat else ""
            if resume:
                params.pop("ephemeral")
                started = await server.request("thread/resume", {**params, "threadId": resume, "excludeTurns": True})
            else:
                started = await server.request("thread/start", params)
        except Exception:
            await server.close()
            raise
        run.thread_id = started["thread"]["id"]
        run.model = str(started.get("model") or "unknown")
        self._runs[run.thread_id] = run
        sess.emit({"type": "message", "text": f"codex thread started (model {run.model})", "model": run.model,
                   "sandbox": params["sandbox"], "approval_policy": params["approvalPolicy"]})
        prompt = prompt_for(role, instructions, context)
        # ADR-209: pictures to look at (a video's keyframes), inside the workspace
        images = [str(p) for p in context.get("images") or []
                  if Path(p).resolve().is_relative_to(Path(sess.workspace)) and Path(p).is_file()]
        await self._start_turn(run, prompt, images)
        return run.thread_id

    async def _start_turn(self, run: _CodexRun, prompt: str, images: list[str] | None = None) -> None:
        params: dict[str, Any] = {
            "threadId": run.thread_id,
            "input": [{"type": "text", "text": prompt, "text_elements": []},
                      *({"type": "localImage", "path": p} for p in images or [])],
        }
        if run.sess.role in STRUCTURED_ROLES:
            params["outputSchema"] = STRUCTURED_ROLES[run.sess.role][0]
        if self.config.get("effort"):
            params["effort"] = str(self.config["effort"])
        try:
            result = await run.server.request("turn/start", params)
        except Exception:
            await run.server.close()
            raise
        run.turn_id = result["turn"]["id"]
        asyncio.create_task(self._watch_exit(run))

    async def _watch_exit(self, run: _CodexRun) -> None:
        await run.server.closed.wait()
        if not run.sess.finished:
            if not run.sess.cancelled:
                run.sess.fail(AdapterError("codex app-server exited unexpectedly: "
                                           + " | ".join(run.server.stderr_tail[-5:])))
            run.sess.done()

    def _wire(self, run: _CodexRun) -> None:
        sess = run.sess

        async def on_notification(method: str, params: dict[str, Any]) -> None:
            if method == "item/completed":
                self._on_item(run, params.get("item") or {})
            elif method == "item/started" and sess.role in CHAT_ROLES:
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("phase") == "commentary":
                    run.asides.add(str(item.get("id")))
                elif item.get("type") == "fileChange":
                    run.edits[str(item.get("id"))] = [str(c.get("path") or "") for c in item.get("changes") or []]
            elif method == "item/agentMessage/delta" and sess.role in CHAT_ROLES:
                item_id = str(params.get("itemId") or "")
                if item_id not in run.asides and params.get("delta"):
                    gap = "\n\n" if run.writing and run.writing != item_id else ""
                    run.writing = item_id
                    sess.emit({"type": "text_delta", "text": gap + str(params["delta"])})
            elif method == "thread/tokenUsage/updated":
                self._on_usage(run, params)
            elif method == "error":
                err = params.get("error") or {}
                sess.emit({"type": "message", "text": f"codex error: {err.get('message', '')}",
                           "will_retry": params.get("willRetry")})
            elif method == "turn/completed":
                await self._on_turn_completed(run, params.get("turn") or {})

        async def on_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            return await self._on_server_request(run, method, params)

        run.server.on_notification = on_notification
        run.server.on_request = on_request

    def _on_usage(self, run: _CodexRun, params: dict[str, Any]) -> None:
        """Codex counts the whole thread. A chat goes on in the same one (ADR-250): only this turn's share counts."""
        now = params.get("tokenUsage") or {}
        total, last = now.get("total") or {}, now.get("last") or {}
        keys = ("inputTokens", "cachedInputTokens", "outputTokens")
        turn = str(params.get("turnId") or "")
        if turn != run.usage_turn:
            run.usage_turn = turn
            run.usage_before = {k: max(0, int(total.get(k) or 0) - int(last.get(k) or 0)) for k in keys}
        run.usage = {k: int(total[k] or 0) - run.usage_before.get(k, 0) for k in keys if total.get(k) is not None}

    def _on_item(self, run: _CodexRun, item: dict[str, Any]) -> None:
        sess, kind = run.sess, item.get("type")
        if kind == "agentMessage":
            run.last_message = str(item.get("text") or "")
            if run.sess.role not in STRUCTURED_ROLES and run.last_message.strip():
                sess.emit({"type": "message", "text": short(run.last_message)})
        elif kind == "commandExecution":
            sess.emit({"type": "tool_call", "tool": "shell", "id": str(item.get("id") or ""),
                       "args": {"command": short(item.get("command"), 2000), "cwd": item.get("cwd"),
                                "exit_code": item.get("exitCode"), "status": item.get("status")}})
            if sess.role == CHAT_WORK_ROLE:   # ADR-223: what it gave back, under its row
                sess.emit({"type": "tool_result", "id": str(item.get("id") or ""),
                           "error": item.get("exitCode") not in (0, None),
                           "text": str(short(str(item.get("aggregatedOutput") or ""), 1500))})
        elif kind == "fileChange":
            for change in item.get("changes") or []:
                if sess.role == CHAT_WORK_ROLE:
                    sess.emit({"type": "tool_call", "tool": "Edit", "args": {"file_path": change.get("path")}})
                sess.emit({"type": "file_changed", "path": change.get("path"),
                           "change": (change.get("kind") or {}).get("type", "update")})
        elif kind == "webSearch":
            sess.emit({"type": "tool_call", "tool": "web_search", "args": {"query": short(item.get("query"), 500)}})
        elif kind in ("mcpToolCall", "dynamicToolCall"):
            sess.emit({"type": "tool_call", "tool": f"{item.get('server') or item.get('namespace') or ''}"
                                                    f"/{item.get('tool')}", "args": short(item.get("arguments"))})

    async def _on_turn_completed(self, run: _CodexRun, turn: dict[str, Any]) -> None:
        sess = run.sess
        u = run.usage or {}
        input_tokens = cache_read = None
        if u.get("inputTokens") is not None:
            # inputTokens includes the cached ones; they cost a tenth (ADR-189)
            cache_read = min(int(u.get("cachedInputTokens") or 0), int(u["inputTokens"]))
            input_tokens = budget_input(int(u["inputTokens"]) - cache_read, 0, cache_read)
        sess.emit({
            "type": "usage", "model": run.model,
            "input_tokens": input_tokens, "output_tokens": u.get("outputTokens"),
            "cache_read_tokens": cache_read,
            "estimated_cost": None,  # app-server does not report cost: shown as unknown
            "source_accuracy": "reported" if u else "unknown",
        })
        status = turn.get("status")
        if status == "completed":
            if sess.role in CHAT_ROLES:
                try:
                    sess.emit({"type": "session", "session_id": run.thread_id})
                    sess.emit(parse_chat_reply(run.last_message))
                except AdapterError as exc:
                    sess.fail(exc)
            elif sess.role in STRUCTURED_ROLES:
                try:
                    sess.emit(STRUCTURED_ROLES[sess.role][2](run.last_message))
                except AdapterError as exc:
                    sess.fail(exc)
        elif status == "interrupted":
            sess.emit({"type": "message", "text": "turn interrupted"})
            if not sess.cancelled:
                sess.fail(AdapterError("codex turn was interrupted"))
        else:
            err = (turn.get("error") or {}).get("message") or f"turn {status}"
            sess.fail(provider_error("codex turn failed", str(err)))
        sess.done()
        await run.server.close()

    async def _on_server_request(self, run: _CodexRun, method: str, params: dict[str, Any]) -> dict[str, Any]:
        sess = run.sess
        if method == "item/commandExecution/requestApproval":
            command = str(params.get("command") or "")
            approved = await self._decide(run, "Bash", {"command": command}, params.get("reason"),
                                          cwd=str(params.get("cwd") or ""))
            return {"decision": "accept" if approved else "decline"}
        if method == "item/fileChange/requestApproval":
            target = params.get("grantRoot") or ""
            files = run.edits.get(str(params.get("itemId")), [])
            if sess.role == CHAT_WORK_ROLE and sess.mode == "manual" and files and not target:
                # 手动确认 (ADR-224): every change is asked about, also in the worktree; the owner sees which file
                every = [await self._decide(run, "Edit", {"file_path": f}, params.get("reason")) for f in files]
                return {"decision": "accept" if all(every) else "decline"}
            approved = await self._decide(run, "FileChangeOutsideSandbox", {"path": target}, params.get("reason"),
                                          force_ask=True)
            return {"decision": "accept" if approved else "decline"}
        if method == "item/permissions/requestApproval":
            # Extra sandbox permissions (network / filesystem) are never granted automatically.
            sess.emit({"type": "tool_decision", "tool": "permissions", "decision": "deny",
                       "reason": "extra sandbox permissions are not granted",
                       "requested": short(params.get("permissions"))})
            return {"permissions": {}, "scope": "turn"}
        if method == "item/tool/requestUserInput":
            sess.emit({"type": "tool_decision", "tool": "requestUserInput", "decision": "deny",
                       "reason": "no interactive user in platform runs"})
            return {"answers": {}}
        if method == "mcpServer/elicitation/request":
            return {"action": "decline", "content": None, "_meta": None}
        if method in ("applyPatchApproval", "execCommandApproval"):
            return {"decision": {"denied": {"rejection": "legacy approval API is not supported by the platform"}}}
        raise LookupError(method)

    async def _decide(self, run: _CodexRun, tool: str, tool_input: dict[str, Any], reason: Any,
                      *, cwd: str = "", force_ask: bool = False) -> bool:
        sess = run.sess
        writes = sess.role in ("developer", CHAT_WORK_ROLE)
        d = decide(tool, tool_input, role="developer" if writes else sess.role, workspace=sess.workspace)
        action = "ask" if force_ask and writes else d.action
        if sess.role == CHAT_WORK_ROLE and not force_ask:   # ADR-224: the permission mode under the input box
            action = chat_mode_decision(d, tool, tool_input, sess.mode).action
        if action == "ask":
            if sess.cancelled:
                return False
            why = f"{d.reason}; codex says: {reason}" if reason else d.reason
            answer = await sess.ask(tool=tool, tool_input=tool_input, reason=why, risk="high", cwd=cwd)
            ok = bool(answer.get("approved"))
            sess.emit({"type": "tool_decision", "tool": tool,
                       "decision": "approved_by_human" if ok else "denied_by_human",
                       "reason": answer.get("reason", "")})
            return ok
        sess.emit({"type": "tool_decision", "tool": tool, "decision": action, "reason": d.reason})
        return action == "allow"

    # ------------------------------------------------------------------ contract
    async def stream_events(self, session_id: str):  # type: ignore[no-untyped-def]
        run = self._runs.get(session_id)
        if run is None:
            raise AdapterError(f"unknown codex thread {session_id}")
        async for event in run.sess.events():
            yield event

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None:
        run = self._runs.get(session_id)
        if run is None:
            raise AdapterError(f"unknown codex thread {session_id}")
        run.sess.resolve(request_id, decision)

    async def say(self, session_id: str, words: list[dict[str, Any]]) -> None:
        """ADR-266: the owner's words for a turn that is at work. Codex takes them into the running turn. When the
        turn has just ended it refuses, no `owner_words_read` follows, and they go into the next round."""
        run = self._runs.get(session_id)
        if run is None or run.sess.finished or not run.turn_id:
            return
        text = owner_words_prompt(words)
        try:
            await run.server.request("turn/steer", {"threadId": run.thread_id, "expectedTurnId": run.turn_id,
                                                    "input": [{"type": "text", "text": text, "text_elements": []}]},
                                     timeout=20)
        except AdapterError:
            return
        run.sess.emit({"type": "owner_words_read", "ids": [w["id"] for w in words]})

    def permission_pending(self, session_id: str, request_id: str) -> bool:
        run = self._runs.get(session_id)
        return run is not None and run.sess.is_pending(request_id)

    async def cancel_run(self, session_id: str) -> None:
        run = self._runs.get(session_id)
        if run is None or run.sess.finished:
            return
        run.sess.cancelled = True
        run.sess.deny_all_pending("run cancelled")
        if run.turn_id:
            with contextlib.suppress(Exception):
                await run.server.request("turn/interrupt", {"threadId": run.thread_id, "turnId": run.turn_id},
                                         timeout=15)
        try:
            await asyncio.wait_for(run.server.closed.wait(), timeout=20)
        except TimeoutError:
            pass
        await run.server.close()
        run.sess.done()

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None:
        """Continue an existing (non-ephemeral) thread with a new turn: thread/resume + turn/start."""
        old = self._runs.get(session_id)
        workspace = str(context.get("workspace") or (old.sess.workspace if old else ""))
        if not workspace:
            raise AdapterError("resume needs context.workspace")
        sess = RunSession(run_id=str(context.get("run_id", "")), role=str(context.get("role", "developer")),
                          workspace=str(Path(workspace).resolve()))
        run = _CodexRun(sess, self._server())
        self._wire(run)
        await run.server.start()
        resumed = await run.server.request("thread/resume", {"threadId": session_id, "cwd": sess.workspace,
                                                             "excludeTurns": True})
        run.thread_id = resumed["thread"]["id"]
        run.model = str(resumed.get("model") or "unknown")
        self._runs[run.thread_id] = run
        await self._start_turn(run, str(context.get("prompt") or "Continue."))
