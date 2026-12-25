"""Generic Agent Client Protocol (ACP) adapter (ADR-037): run any agent that speaks ACP over stdio.

Written against the official ACP schema v1.19.0 (protocol version 1). The tests check every message
this client sends against the pydantic models of the `agent-client-protocol` Python package (`acp/schema.py`),
now 1.1.0, which still speaks protocol version 1 (`acp/meta.py`). Transport: JSON-RPC 2.0, one JSON object per line,
on the agent's stdin/stdout. The platform is the ACP *client*:

  client -> agent   initialize, session/new, session/prompt, session/cancel (notification)
  agent -> client   session/request_permission, fs/read_text_file, fs/write_text_file
  notifications     session/update (agent_message_chunk, tool_call, tool_call_update, ...)

What the client offers: `fs.readTextFile` / `fs.writeTextFile`, both confined to the run's workspace
(writes only for developer runs, never `.git`), and no `terminal`. Permission requests go through the
same platform policy as Claude Code and Codex: reads and in-worktree edits are allowed, shell commands
outside the allowlist and network access become a human tool approval, reviewers are read-only.

The agent's own built-in tools run inside the agent process, which the platform cannot sandbox beyond
its working directory and a minimal environment: only enable ACP agents you trust.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import tempfile
import uuid
from typing import Any

from app.adapters._session import RunSession, short
from app.adapters.base import AdapterError, AdapterNotAvailable
from app.adapters.claude import SECRET_ENV, other_account_env
from app.adapters.local_llm import MAX_WRITE_BYTES, _Workspace
from app.adapters.policy import decide
from app.adapters.prompts import PLATFORM_RULES, STRUCTURED_ROLES, prompt_for

PROTOCOL_VERSION = 1
CLIENT_INFO = {"name": "aiops_centre", "title": "AI Ops Centre", "version": "0.2.0"}
# The only variables an ACP agent gets, plus the names an admin lists in `pass_env`.
BASE_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
READ_KINDS = {"read", "search", "think"}
EDIT_KINDS = {"edit", "delete", "move"}
MAX_MESSAGE_CHARS = 4_000


def parse_command(value: Any) -> list[str]:
    """`command` in the agent config: an argv list, or a string split like a shell would (no shell runs)."""
    if isinstance(value, list):
        return [str(v) for v in value if str(v)]
    if isinstance(value, str) and value.strip():
        return shlex.split(value)
    return []


class _AcpRun:
    def __init__(self, sess: RunSession, ws: _Workspace) -> None:
        self.sess = sess
        self.ws = ws
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id = ""
        self.next_id = 0
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.text: list[str] = []          # agent text since the last flush
        self.all_text: list[str] = []      # the whole answer (structured roles parse it)
        self.stderr_tail: list[str] = []
        self.readers: list[asyncio.Task[None]] = []
        self.handlers: set[asyncio.Task[None]] = set()  # keep references: the loop only holds weak ones


class AcpAdapter:
    name = "acp"

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.command = parse_command(self.config.get("command") or os.environ.get("ACP_AGENT_COMMAND", ""))
        self._runs: dict[str, _AcpRun] = {}

    # ------------------------------------------------------------------ process + JSON-RPC
    def _env(self) -> dict[str, str]:
        names = list(BASE_ENV) + [str(n) for n in self.config.get("pass_env") or []]
        env = {k: os.environ[k] for k in names
               if k not in SECRET_ENV and not other_account_env(k) and os.environ.get(k)}
        env["HOME"] = os.environ.get("HOME", "/tmp")
        return env

    async def _spawn(self, run: _AcpRun, cwd: str) -> None:
        if not self.command:
            raise AdapterNotAvailable("no ACP agent command set (Agent centre → command)")
        if shutil.which(self.command[0]) is None and not os.path.isfile(self.command[0]):
            raise AdapterNotAvailable(f"ACP agent command not found: {self.command[0]}")
        run.proc = await asyncio.create_subprocess_exec(
            *self.command, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._env(), limit=16 * 1024 * 1024)
        run.readers = [asyncio.create_task(self._read(run)), asyncio.create_task(self._read_stderr(run))]

    async def _send(self, run: _AcpRun, message: dict[str, Any]) -> None:
        proc = run.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise AdapterError("ACP agent is not running")
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await proc.stdin.drain()

    async def _request(self, run: _AcpRun, method: str, params: dict[str, Any], timeout: float | None) -> Any:
        run.next_id += 1
        rid = run.next_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        run.pending[rid] = fut
        await self._send(run, {"id": rid, "method": method, "params": params})
        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError as exc:
            raise AdapterError(f"{method}: no answer from the ACP agent in {timeout}s") from exc
        finally:
            run.pending.pop(rid, None)

    async def _read(self, run: _AcpRun) -> None:
        assert run.proc is not None and run.proc.stdout is not None
        try:
            while True:
                line = await run.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # agents may log to stdout by mistake; ignore non-JSON lines
                if not isinstance(msg, dict):
                    continue
                if "method" not in msg and "id" in msg:
                    fut = run.pending.get(msg["id"])
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            err = msg["error"] or {}
                            fut.set_exception(AdapterError(f"ACP agent error: {err.get('message', err)}"))
                        else:
                            fut.set_result(msg.get("result"))
                elif "method" in msg and "id" in msg:
                    handler = asyncio.create_task(self._answer(run, msg))
                    run.handlers.add(handler)
                    handler.add_done_callback(run.handlers.discard)
                elif msg.get("method") == "session/update":
                    self._on_update(run, msg.get("params") or {})
        finally:
            tail = " | ".join(run.stderr_tail[-5:])
            for fut in run.pending.values():
                if not fut.done():
                    fut.set_exception(AdapterError(f"ACP agent exited{': ' + tail if tail else ''}"))

    async def _read_stderr(self, run: _AcpRun) -> None:
        assert run.proc is not None and run.proc.stderr is not None
        while True:
            line = await run.proc.stderr.readline()
            if not line:
                return
            run.stderr_tail = (run.stderr_tail + [line.decode(errors="ignore").strip()[:500]])[-20:]

    async def _answer(self, run: _AcpRun, msg: dict[str, Any]) -> None:
        method, params = str(msg["method"]), msg.get("params") or {}
        try:
            if method == "session/request_permission":
                result: dict[str, Any] = await self._permission(run, params)
            elif method == "fs/read_text_file":
                result = self._read_file(run, params)
            elif method == "fs/write_text_file":
                result = self._write_file(run, params)
            else:
                await self._send(run, {"id": msg["id"], "error": {"code": -32601,
                                                                  "message": f"method not supported: {method}"}})
                return
            await self._send(run, {"id": msg["id"], "result": result})
        except (PermissionError, ValueError, OSError, KeyError) as exc:
            with contextlib.suppress(Exception):
                await self._send(run, {"id": msg["id"], "error": {"code": -32602, "message": str(exc)[:500]}})
        except Exception as exc:  # noqa: BLE001 - never let one request kill the reader
            with contextlib.suppress(Exception):
                await self._send(run, {"id": msg["id"], "error": {"code": -32603, "message": str(exc)[:500]}})

    # ------------------------------------------------------------------ agent -> client
    def _read_file(self, run: _AcpRun, params: dict[str, Any]) -> dict[str, Any]:
        path = str(params["path"])
        text = run.ws.read(path)
        line, limit = params.get("line"), params.get("limit")
        if line or limit:
            lines = text.splitlines(keepends=True)
            start = max(int(line or 1) - 1, 0)
            text = "".join(lines[start:start + int(limit)] if limit else lines[start:])
        run.sess.emit({"type": "tool_call", "tool": "fs/read_text_file", "args": {"path": path}})
        return {"content": text}

    def _write_file(self, run: _AcpRun, params: dict[str, Any]) -> dict[str, Any]:
        path, content = str(params["path"]), str(params.get("content", ""))
        if run.sess.role in STRUCTURED_ROLES:
            raise PermissionError(f"{run.sess.role} runs are read-only")
        if len(content.encode()) > MAX_WRITE_BYTES:
            raise ValueError(f"file too large (max {MAX_WRITE_BYTES} bytes)")
        run.ws.write(path, content)
        rel = str(run.ws.resolve(path).relative_to(run.ws.root))
        run.sess.emit({"type": "file_changed", "path": rel, "change": "written"})
        return {}

    async def _permission(self, run: _AcpRun, params: dict[str, Any]) -> dict[str, Any]:
        sess = run.sess
        call = params.get("toolCall") or {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        tool, tool_input = self._policy_view(call)
        role = "developer" if sess.role not in STRUCTURED_ROLES else sess.role
        if tool == "Write":
            decisions = [decide(tool, {"file_path": p}, role=role, workspace=sess.workspace)
                         for p in tool_input.get("paths") or []]
            d = next((x for x in decisions if x.action != "allow"), decisions[0]) if decisions else \
                decide("UnknownEdit", {}, role=role, workspace=sess.workspace)
        else:
            d = decide(tool, tool_input, role=role, workspace=sess.workspace,
                       network_allowlist=sess.network_allowlist)
        action = d.action
        if action == "ask":
            if sess.cancelled:
                return {"outcome": {"outcome": "cancelled"}}
            answer = await sess.ask(tool=tool, tool_input=tool_input,
                                    reason=f"{d.reason}; agent: {call.get('title') or ''}".strip("; "),
                                    risk=d.risk or "high")
            action = "allow" if answer.get("approved") else "deny"
            sess.emit({"type": "tool_decision", "tool": tool,
                       "decision": "approved_by_human" if action == "allow" else "denied_by_human",
                       "reason": answer.get("reason", "")})
        else:
            sess.emit({"type": "tool_decision", "tool": tool, "decision": action, "reason": d.reason})
        if sess.cancelled:
            return {"outcome": {"outcome": "cancelled"}}
        # Only ever pick a one-time option: the platform decides every call again.
        wanted = "allow_once" if action == "allow" else "reject_once"
        choice = next((o for o in options if o.get("kind") == wanted), None)
        if choice is None and action != "allow":
            choice = next((o for o in options if o.get("kind") == "reject_always"), None)
        if choice is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": str(choice.get("optionId"))}}

    @staticmethod
    def _policy_view(call: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Translate an ACP tool call into the names the platform policy knows."""
        kind = str(call.get("kind") or "other")
        raw = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        paths = [str(loc.get("path")) for loc in call.get("locations") or [] if isinstance(loc, dict)
                 and loc.get("path")]
        if kind in READ_KINDS:
            return "Read", {"path": paths[0]} if paths else {}
        if kind in EDIT_KINDS:
            return "Write", {"paths": paths, "title": str(call.get("title") or "")}
        if kind == "execute":
            command = raw.get("command") if raw else None
            if isinstance(command, list):
                command = shlex.join(str(c) for c in command)
            return "Bash", {"command": str(command or call.get("title") or "")}
        if kind == "fetch":
            return "WebFetch", {"title": str(call.get("title") or ""), "input": short(raw)}
        return f"acp:{kind}", {"title": str(call.get("title") or ""), "input": short(raw)}

    # ------------------------------------------------------------------ notifications
    def _flush(self, run: _AcpRun) -> None:
        text = "".join(run.text).strip()
        run.text = []
        if text:
            run.sess.emit({"type": "message", "text": text[:MAX_MESSAGE_CHARS]})

    def _on_update(self, run: _AcpRun, params: dict[str, Any]) -> None:
        if params.get("sessionId") != run.session_id:
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text":
                run.text.append(str(content.get("text", "")))
                run.all_text.append(str(content.get("text", "")))
        elif kind == "tool_call":
            self._flush(run)
            run.sess.emit({"type": "tool_call", "tool": str(update.get("title") or update.get("kind") or "tool"),
                           "args": short({"kind": update.get("kind"), "input": update.get("rawInput"),
                                          "locations": update.get("locations")})})
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            run.sess.emit({"type": "tool_result", "tool_call_id": str(update.get("toolCallId", "")),
                           "status": update.get("status")})

    # ------------------------------------------------------------------ contract
    async def check_health(self) -> dict[str, Any]:
        if not self.command:
            return {"status": "unhealthy", "detail": "no ACP agent command set (Agent centre → command)"}
        # An empty, read-only workspace: an agent that sends file requests during the check gets nothing.
        with tempfile.TemporaryDirectory(prefix="acp-health-") as empty:
            run = _AcpRun(RunSession(run_id="health", role="reviewer", workspace=empty), _Workspace(empty))
            try:
                await self._spawn(run, empty)
                init = await self._initialize(run, timeout=20)
            except AdapterError as exc:
                return {"status": "unhealthy", "detail": str(exc)}
            finally:
                await self._close(run)
        info = init.get("agentInfo") or {}
        version = f"{info.get('name', 'acp agent')} {info.get('version', '')}".strip()
        return {"status": "healthy", "detail": f"{version}, ACP protocol {init.get('protocolVersion')}",
                "version": version}

    async def _initialize(self, run: _AcpRun, timeout: float = 60) -> dict[str, Any]:
        result = await self._request(run, "initialize", {
            "protocolVersion": PROTOCOL_VERSION, "clientInfo": CLIENT_INFO,
            "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": False},
        }, timeout)
        if not isinstance(result, dict) or result.get("protocolVersion") != PROTOCOL_VERSION:
            got = result.get("protocolVersion") if isinstance(result, dict) else result
            raise AdapterError(f"ACP agent speaks protocol version {got}, the platform needs {PROTOCOL_VERSION}")
        return result

    async def start_run(
        self, *, run_id: str, role: str, workspace: str, instructions: str, context: dict[str, Any]
    ) -> str:
        sess = RunSession(run_id=run_id, role=role, workspace=workspace)
        sess.network_allowlist = list(context.get("network_allowlist") or [])
        run = _AcpRun(sess, _Workspace(workspace))
        await self._spawn(run, workspace)
        try:
            await self._initialize(run)
            new = await self._request(run, "session/new", {"cwd": str(run.ws.root), "mcpServers": []}, 60)
        except AdapterError:
            await self._close(run)
            raise
        run.session_id = str((new or {}).get("sessionId") or "")
        if not run.session_id:
            await self._close(run)
            raise AdapterError("ACP agent returned no sessionId")
        prompt = PLATFORM_RULES + "\n" + prompt_for(role, instructions, context)
        if role in STRUCTURED_ROLES:
            prompt += ("\n\nYou cannot change files in this run. End your reply with only the JSON object, "
                       "matching this JSON Schema:\n" + json.dumps(STRUCTURED_ROLES[role][0]))
        key = f"acp-{run_id}-{uuid.uuid4().hex[:8]}"
        self._runs[key] = run
        sess.task = asyncio.create_task(self._turn(run, prompt))
        return key

    async def _turn(self, run: _AcpRun, prompt: str) -> None:
        sess = run.sess
        try:
            result = await self._request(run, "session/prompt", {
                "sessionId": run.session_id, "prompt": [{"type": "text", "text": prompt}]}, None)
            self._flush(run)
            result = result if isinstance(result, dict) else {}
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else None
            sess.emit({"type": "usage", "model": str(self.config.get("model") or self.command[0]),
                       "input_tokens": usage.get("inputTokens") if usage else None,
                       "output_tokens": usage.get("outputTokens") if usage else None,
                       "estimated_cost": None, "source_accuracy": "reported" if usage else "unknown"})
            stop = result.get("stopReason")
            if stop == "cancelled" or sess.cancelled:
                sess.emit({"type": "message", "text": "cancelled by platform"})
            elif stop != "end_turn":
                sess.fail(AdapterError(f"ACP agent stopped: {stop}"))
            elif sess.role in STRUCTURED_ROLES:
                sess.emit(STRUCTURED_ROLES[sess.role][2](_last_json("".join(run.all_text))))
        except AdapterError as exc:
            sess.fail(exc)
        finally:
            sess.done()
            await self._close(run)

    async def _close(self, run: _AcpRun) -> None:
        proc = run.proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                assert proc.stdin is not None
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        for task in [*run.readers, *run.handlers]:
            task.cancel()

    async def stream_events(self, session_id: str):  # type: ignore[no-untyped-def]
        run = self._runs.get(session_id)
        if run is None:
            raise AdapterError(f"unknown ACP run {session_id}")
        async for event in run.sess.events():
            yield event

    async def respond_to_approval(self, session_id: str, request_id: str, decision: dict[str, Any]) -> None:
        run = self._runs.get(session_id)
        if run is None:
            raise AdapterError(f"unknown ACP run {session_id}")
        run.sess.resolve(request_id, decision)

    def permission_pending(self, session_id: str, request_id: str) -> bool:
        run = self._runs.get(session_id)
        return run is not None and run.sess.is_pending(request_id)

    async def cancel_run(self, session_id: str) -> None:
        run = self._runs.get(session_id)
        if run is None or run.sess.finished:
            return
        run.sess.cancelled = True
        run.sess.deny_all_pending("run cancelled")
        with contextlib.suppress(Exception):
            await self._send(run, {"method": "session/cancel", "params": {"sessionId": run.session_id}})
        # The agent must answer the prompt with stopReason "cancelled"; stop it if it does not.
        if run.sess.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(run.sess.task), timeout=10)
            except (TimeoutError, Exception):  # noqa: BLE001
                await self._close(run)

    async def resume_run(self, session_id: str, context: dict[str, Any]) -> None:
        raise AdapterError("ACP adapter does not resume (ADR-007: recovery starts a new run)")


def _last_json(text: str) -> Any:
    """The last top-level JSON object in the agent's reply (agents often write prose first)."""
    decoder = json.JSONDecoder()
    found: Any = None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            found = obj
        i = text.find("{", end)
    return found if found is not None else text
