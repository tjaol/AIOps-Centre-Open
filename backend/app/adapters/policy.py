"""Platform tool policy shared by the real adapters (spec §9, §10.1(2)).

The adapters ask this module what to do with each tool call an agent wants to make:

  allow  the call runs without asking anyone (read-only, or a write inside the run's own worktree)
  deny   the call is refused and the agent is told why
  ask    a human must decide: the adapter emits a `permission_request` event and the platform
         puts a tool approval in the approval inbox

Repository content is untrusted: nothing an agent or a repo file says can change this policy.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

Action = Literal["allow", "deny", "ask"]

# Claude Code built-in tools that only read.
READ_ONLY_TOOLS = {"StructuredOutput", "Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite", "TodoRead"}
# Claude Code built-in tools that write a file named in their input.
WRITE_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
# Tools that reach the network. They always need a human.
NETWORK_TOOLS = {"WebFetch", "WebSearch"}

# Shell commands a developer may run without asking even when the command is NOT sandboxed.
# Kept deliberately short: anything that installs, deletes broadly, or talks to the network asks.
SAFE_COMMANDS = {
    "ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "rg", "find", "diff", "sort", "uniq",
    "true", "false", "test", "stat", "file", "tree", "which",
}
SAFE_GIT_SUBCOMMANDS = {"status", "diff", "log", "show", "branch", "rev-parse", "ls-files"}
_SHELL_META = re.compile(r"[;&|`$<>(){}\n]")


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    risk: str = "low"  # low / medium / high — shown on the approval card


def _inside(path: str, root: str) -> bool:
    """True when `path` resolves inside `root`, following symlinks (no `..` or symlink escape)."""
    if not path or not root:
        return False
    base = Path(root).resolve()
    target = Path(path) if os.path.isabs(path) else base / path
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError):
        return False
    return resolved == base or base in resolved.parents


def _protected(path: str, root: str) -> bool:
    """Paths inside the worktree that an agent must not write (git metadata)."""
    base = Path(root).resolve()
    target = Path(path) if os.path.isabs(path) else base / path
    rel = target.resolve().relative_to(base) if _inside(str(target), root) else None
    return rel is not None and (rel.parts[:1] == (".git",))


def is_safe_command(command: str) -> bool:
    """A single simple command from the allowlist, with no shell operators."""
    if not command or _SHELL_META.search(command):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    prog = os.path.basename(argv[0])
    if prog == "git":
        return len(argv) > 1 and argv[1] in SAFE_GIT_SUBCOMMANDS
    if prog == "find" and any(a in ("-exec", "-execdir", "-delete", "-ok") for a in argv):
        return False
    return prog in SAFE_COMMANDS


def domain_allowed(host: str, allowlist: list[str]) -> bool:
    """`example.com` matches only itself; `*.example.com` matches its subdomains, not itself."""
    host = host.strip().lower().rstrip(".").split(":")[0]
    if not host:
        return False
    for entry in allowlist:
        entry = entry.strip().lower()
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and host != entry[2:]:
                return True
        elif host == entry:
            return True
    return False


def decide(
    tool: str,
    tool_input: dict[str, Any],
    *,
    role: str,
    workspace: str,
    network_allowlist: list[str] | None = None,
    web: bool = False,
) -> Decision:
    """Decide one tool call.

    role              developer / reviewer / planner (reviewer and planner are read-only)
    workspace         the only directory the agent may write (developer) or read (reviewer)
    network_allowlist domains the developer's sandboxed shell may reach (ADR-027)
    web               ADR-199: the run may search the web and fetch pages (brainstorm answers only)

    Shell commands that run inside the provider's own OS sandbox never reach this function:
    Claude Code auto-allows sandboxed Bash, and Codex only asks when a command needs to leave
    its sandbox. So every command seen here would run unsandboxed and is treated that way.
    """
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or "")

    if tool in READ_ONLY_TOOLS:
        if path and not _inside(path, workspace):
            return Decision("deny", f"{tool} outside the workspace is not allowed: {path}", "medium")
        return Decision("allow", "read-only tool inside the workspace")

    if web and tool in NETWORK_TOOLS:
        # ADR-199: a brainstorm answer reads the links the owner gave and searches the web. It only reads:
        # no shell, no writes, so a page it fetches cannot make it change anything.
        return Decision("allow", "web access for a brainstorm answer")

    if role != "developer":
        # Reviewers and planners are read-only (spec §8.1, §9). They never run commands or write files;
        # the platform has already run the tests and passes the result in.
        return Decision("deny", f"reviewer runs are read-only; {tool} is not allowed", "low")

    if tool in WRITE_TOOLS:
        if not path:
            return Decision("deny", f"{tool} without a file path", "medium")
        if not _inside(path, workspace):
            return Decision("deny", f"writing outside the run's worktree is not allowed: {path}", "high")
        if _protected(path, workspace):
            return Decision("deny", "agents must not modify git metadata; the platform commits", "high")
        return Decision("allow", "write inside the run's own worktree")

    if tool == "Bash":
        command = str(tool_input.get("command") or "")
        if is_safe_command(command):
            return Decision("allow", "read-only command from the platform allowlist")
        return Decision("ask", "shell command outside the allowlist", "high")

    if tool == "SandboxNetworkAccess":
        # Claude Code asks this while a sandboxed command is already trying to connect; the request is
        # withdrawn as soon as the command gives up (seconds), so a human could never answer in time.
        # The sandbox already lets allowlisted hosts through without asking; this covers any other host.
        host = str(tool_input.get("host", ""))
        if role == "developer" and domain_allowed(host, network_allowlist or []):
            return Decision("allow", f"{host} is on the network allowlist")
        return Decision("deny", f"{host or 'that host'} is not on the network allowlist (Settings page)", "medium")

    if tool in NETWORK_TOOLS:
        return Decision("ask", "network access", "medium")

    # Sub-agents, MCP tools, anything new: a human decides.
    return Decision("ask", f"tool {tool} is not covered by the platform policy", "medium")


# ---------------------------------------------------------------------------------------------------------
# Commands only a person may allow, whatever the approval policy (ADR-133, ADR-185).

HUMAN_ONLY = re.compile(
    # Only what is truly dangerous or cannot be undone (ADR-133, loosened at the owner's request):
    # sending data out, reading credentials, privilege / container escape, wiping, rewriting shared history.
    r"(\bcurl\b|\bwget\b|\bssh\b|\bscp\b|\brsync\b|\bnc\b|\bnetcat\b|\btelnet\b|\bftp\b|"
    r"\bsudo\b|\bsu\s|\bdocker\b|\bkubectl\b|"
    # `env` only where it prints the environment (alone, or piped / redirected); `env -i cmd` and a Python
    # variable `env = ...` are not that (ADR-185). `.env.example` and friends are templates, not secrets.
    r"\bprintenv\b|(^|[;&|(]|&&|\|\|)\s*env\s*($|[|>;&)])|/proc/|"
    r"(^|[\s/'\"=])\.env\b(?!\.(example|sample|template|dist)\b)|\.credentials|\bid_rsa|"
    r"\.claude|\.codex|\.ssh|/home/|/root|~/|\$HOME|"
    r"\brm\s+-[a-z]*r[a-z]*\s+(/|~|\.\.|\*)|\bmkfs\b|\bdd\s+if=|"
    r"\bgit\s+(push|remote)|\bgit\s+reset\s+--hard\s+origin|"
    r"\bbase64\s+-d.*\|\s*(ba)?sh|\bpython3?\s+-c\b.*\b(socket|urllib|requests|http)\b)",
    re.IGNORECASE | re.MULTILINE,
)


# A heredoc start: <<EOF, <<-EOF, <<'EOF', << "EOF".
_HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][\w.-]*)\2")
# Programs whose heredoc body is only written to a file, never run, when they get it on stdin.
_DATA_SINKS = {"cat", "tee"}
# A shell escape inside a string (printf 'a\nc'), which made "\nc" look like the command nc.
_ESCAPE = re.compile(r"\\[nrtv0abfe]")


def scan_text(tool_input: Any) -> str:
    """ADR-185: the part of a tool call that is actually executed, for the person-only check.

    The check used to run over json.dumps of the whole input, so it matched words inside file contents
    written with `cat > file <<'EOF'` (a README that says "sudo apt-get" or "Docker Desktop"), JSON escapes
    ("\\nc" as the command nc) and Python variables (`env = {...}`). With approval_policy = none those false
    hits were the only thing still waiting for a person, and nobody answered: 11 commands expired, 8 of them
    on the night of Dec 10, all of them file writes in the agent's own worktree.

    Heredoc bodies fed to cat / tee (a file being written) are dropped; bodies fed to anything else (python,
    bash, node...) are code that runs and are kept. Every command line itself is always kept."""
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            pass
    if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
        command = tool_input["command"]
        rest = {k: v for k, v in tool_input.items() if k not in ("command", "description", "timeout")}
    elif isinstance(tool_input, str):
        command, rest = tool_input, {}
    else:
        return _ESCAPE.sub(" ", json.dumps(tool_input, ensure_ascii=False, default=str))
    kept: list[str] = []
    pending: list[tuple[str, bool, bool]] = []   # (delimiter, strip tabs, keep the body)
    for line in command.split("\n"):
        if pending:
            delim, strip, keep = pending[0]
            if (line.lstrip("\t") if strip else line).strip() == delim:
                pending.pop(0)
            elif keep:
                kept.append(line)
            continue
        kept.append(line)
        for m in _HEREDOC.finditer(line):
            # `cat <<EOF | bash` runs the body after all.
            runs = _heredoc_consumer(line[:m.start()]) not in _DATA_SINKS or "|" in line[m.end():]
            pending.append((m.group(3), m.group(1) == "-", runs))
    text_ = "\n".join(kept)
    if rest:
        text_ += "\n" + json.dumps(rest, ensure_ascii=False, default=str)
    return _ESCAPE.sub(" ", text_)


def _heredoc_consumer(before: str) -> str:
    """The program that reads a heredoc: the first word of the last simple command before `<<`."""
    segment = re.split(r"&&|\|\||[;|&(]", before)[-1].strip()
    words = [w for w in segment.split() if "=" not in w.split("/")[0]] if segment else []
    return words[0].rsplit("/", 1)[-1] if words else ""


def person_only(tool_input: Any) -> str:
    """The dangerous part of a tool call that only a person may allow, or "" when there is none."""
    hit = HUMAN_ONLY.search(scan_text(tool_input))
    return hit.group(0) if hit else ""


def chat_mode_decision(d: Any, tool: str, tool_input: dict[str, Any], mode: str) -> Any:
    """ADR-224: the chat's permission mode on top of the developer policy (like Claude Code's modes).
    manual: file edits wait for the owner too; accept_edits: the developer policy as it is; auto: what the
    policy would ask about runs, except what only a person may allow (ADR-133). A deny stays a deny."""
    if mode == "manual" and d.action == "allow" and tool in WRITE_TOOLS:
        return Decision("ask", "manual mode: every file change waits for the owner", "low")
    if mode == "auto" and d.action == "ask" and not person_only(tool_input):
        return Decision("allow", "auto mode")
    return d
