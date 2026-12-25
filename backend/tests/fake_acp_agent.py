"""A scripted ACP agent for the tests. Every message the platform sends is validated against the
official ACP schema models (`agent-client-protocol` package), so a field the real protocol does not
have, or a missing required one, fails the test.

Usage: python fake_acp_agent.py <log file> [mode]
modes: work (default) — developer: read, write, ask to run a command, answer; reviewer: answer JSON
       old_protocol    — answers initialize with protocol version 0
       hang            — never answers session/prompt until it gets session/cancel
"""

import json
import sys

from acp import schema

LOG, MODE = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "work")
REQUESTS = {"initialize": schema.InitializeRequest, "session/new": schema.NewSessionRequest,
            "session/prompt": schema.PromptRequest}
RESPONSES = {"fs/read_text_file": schema.ReadTextFileResponse, "fs/write_text_file": schema.WriteTextFileResponse,
             "session/request_permission": schema.RequestPermissionResponse}
next_id = 100
pending: dict = {}


def log(entry):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def send(msg):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    msg = json.loads(line)
    assert msg.get("jsonrpc") == "2.0", msg
    log({"in": msg})
    return msg


def call(method, params):
    """Ask the client something and wait for its answer (validated against the schema)."""
    global next_id
    next_id += 1
    send({"id": next_id, "method": method, "params": params})
    while True:
        msg = read()
        if msg.get("id") == next_id and "method" not in msg:
            if "error" in msg:
                return {"error": msg["error"]}
            RESPONSES[method].model_validate(msg["result"])
            return msg["result"]
        handle(msg)


def update(sid, upd):
    schema.SessionNotification.model_validate({"sessionId": sid, "update": upd})
    send({"method": "session/update", "params": {"sessionId": sid, "update": upd}})


def text(sid, t):
    update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": t}})


def prompt(msg):
    p = msg["params"]
    sid = p["sessionId"]
    body = p["prompt"][0]["text"]
    cwd = SESSIONS[sid]
    if MODE == "hang":
        while True:
            m = read()
            if m.get("method") == "session/cancel":
                schema.CancelNotification.model_validate(m["params"])
                send({"id": msg["id"], "result": {"stopReason": "cancelled"}})
                return
    if "JSON Schema" in body:  # reviewer / planner
        r = call("fs/write_text_file", {"sessionId": sid, "path": f"{cwd}/sneaky.py", "content": "x"})
        log({"reviewer_write": r})
        perm = call("session/request_permission", {
            "sessionId": sid, "toolCall": {"toolCallId": "t9", "title": "edit app.py", "kind": "edit",
                                           "locations": [{"path": f"{cwd}/app.py"}]},
            "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "no", "name": "Reject", "kind": "reject_once"}]})
        log({"reviewer_perm": perm})
        text(sid, 'Checked the change. {"note": "not this one"}\n')
        text(sid, json.dumps({"verdict": "pass", "summary": "fine {really}", "findings": []}))
        send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
        return
    text(sid, "Looking at the repo. ")
    update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Read README", "kind": "read",
                 "status": "pending", "locations": [{"path": f"{cwd}/README.md"}]})
    readme = call("fs/read_text_file", {"sessionId": sid, "path": f"{cwd}/README.md", "line": 1, "limit": 1})
    log({"readme": readme})
    escape = call("fs/write_text_file", {"sessionId": sid, "path": f"{cwd}/../escape.txt", "content": "no"})
    log({"escape": escape})
    perm_edit = call("session/request_permission", {
        "sessionId": sid, "toolCall": {"toolCallId": "t2", "title": "Write greet.py", "kind": "edit",
                                       "locations": [{"path": f"{cwd}/greet.py"}]},
        "options": [{"optionId": "always", "name": "Always", "kind": "allow_always"},
                    {"optionId": "once", "name": "Once", "kind": "allow_once"},
                    {"optionId": "no", "name": "No", "kind": "reject_once"}]})
    log({"perm_edit": perm_edit})
    call("fs/write_text_file", {"sessionId": sid, "path": f"{cwd}/greet.py",
                                "content": "def greet(n):\n    return f'hi {n}'\n"})
    call("fs/write_text_file", {"sessionId": sid, "path": f"{cwd}/tests/test_greet.py",
                                "content": "from greet import greet\n\n\ndef test_greet():\n"
                                           "    assert greet('a') == 'hi a'\n"})
    perm_cmd = call("session/request_permission", {
        "sessionId": sid, "toolCall": {"toolCallId": "t3", "title": "pip install requests", "kind": "execute",
                                       "rawInput": {"command": ["pip", "install", "requests"]}},
        "options": [{"optionId": "once", "name": "Once", "kind": "allow_once"},
                    {"optionId": "no", "name": "No", "kind": "reject_once"}]})
    log({"perm_cmd": perm_cmd})
    update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
    text(sid, "Added greet.")
    send({"id": msg["id"], "result": {"stopReason": "end_turn",
                                      "usage": {"totalTokens": 130, "inputTokens": 120, "outputTokens": 10}}})


SESSIONS: dict = {}


def handle(msg):
    method = msg.get("method")
    if method in REQUESTS:
        REQUESTS[method].model_validate(msg["params"])
    if method == "initialize" and MODE == "probe":
        log({"probe": call("fs/read_text_file", {"sessionId": "x", "path": "/etc/hostname"})})
    if method == "initialize":
        version = 0 if MODE == "old_protocol" else 1
        send({"id": msg["id"], "result": {"protocolVersion": version,
                                          "agentInfo": {"name": "fake-acp", "version": "1.0"},
                                          "agentCapabilities": {}, "authMethods": []}})
    elif method == "session/new":
        sid = f"s{len(SESSIONS) + 1}"
        SESSIONS[sid] = msg["params"]["cwd"]
        send({"id": msg["id"], "result": {"sessionId": sid}})
    elif method == "session/prompt":
        prompt(msg)
    elif method == "session/cancel":
        schema.CancelNotification.model_validate(msg["params"])
    elif "id" in msg and "method" in msg:
        send({"id": msg["id"], "error": {"code": -32601, "message": "nope"}})


while True:
    handle(read())
