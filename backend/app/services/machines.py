"""The owner's own machines (ADR-201): registering them, the platform's SSH key, setup scripts, danger checks.

Two ways to reach a machine:

  ssh    the platform logs in with its own key over Tailscale. The setup script turns on the machine's SSH
         server, adds the platform's public key (on macOS / Linux only usable from Tailscale addresses) and
         reports the machine's host key, which is pinned: a different key later refuses the connection.
  agent  a small program on the machine (scripts/machine-agent.py, standard library only, macOS / Linux) keeps
         a connection out to the platform with its own token and opens shells when asked. Nothing listens
         on the machine.

The private key lives in the api container only (the install's projects/ folder, which the worker that runs
agents never mounts), is never sent anywhere and never shown. Enrolment codes are one-time and short-lived.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppSetting, Machine
from app.services import runtime_settings
from app.services.errors import DomainError

OSES = ("linux", "macos", "windows")
CONNECTIONS = ("ssh", "agent")
ENROLL_KEY = "machine_enroll_codes"
ENROLL_TTL = timedelta(hours=1)
SETUP_DIR = Path(__file__).resolve().parent / "machine_setup"
_NAME = re.compile(r"^[\w .\-一-鿿]{1,100}$")
_USER = re.compile(r"^[A-Za-z0-9._\-\\@ ]{1,100}$")
_HOST = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,253}$")
_HOST_KEY = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521|ssh-rsa) "
                       r"[A-Za-z0-9+/=]{40,1200}$")


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- the platform's SSH key


def key_dir() -> Path:
    s = get_settings()
    if s.machine_key_dir:
        return Path(s.machine_key_dir)
    if s.quick_projects_root:   # the install's projects/ folder: api only, ignored by git
        return Path(s.quick_projects_root) / ".aiops-machines"
    return Path(s.workspace_root).parent / ".aiops-machines"


def _key_path() -> Path:
    return key_dir() / "platform_ed25519"


def private_key() -> Any:
    """The platform's SSH key, made on first use (ed25519)."""
    import asyncssh

    path = _key_path()
    if path.is_file():
        return asyncssh.import_private_key(path.read_bytes())
    path.parent.mkdir(parents=True, exist_ok=True)
    key = asyncssh.generate_private_key("ssh-ed25519", comment="aiops-centre")
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(key.export_private_key())
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    return key


def public_key() -> str:
    return str(private_key().export_public_key().decode().strip())


# --------------------------------------------------------------------------- enrolment codes


def _codes(db: Session) -> tuple[AppSetting | None, dict[str, Any]]:
    row = db.get(AppSetting, ENROLL_KEY)
    value = row.value if row is not None and isinstance(row.value, dict) else {}
    now = _now().timestamp()
    return row, {k: v for k, v in value.items() if isinstance(v, dict) and float(v.get("expires", 0)) > now}


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def new_code(db: Session, *, base_url: str, os_name: str, connection: str, name: str = "") -> dict[str, Any]:
    if os_name not in OSES:
        raise DomainError(f"os must be one of {', '.join(OSES)}", status=422, code="bad_os")
    if connection not in CONNECTIONS:
        raise DomainError("connection must be ssh or agent", status=422, code="bad_connection")
    if connection == "agent" and os_name == "windows":
        raise DomainError("Windows 用 SSH 接入（小代理支持 macOS 和 Linux）", status=422, code="agent_not_on_windows")
    base_url = base_url.strip().rstrip("/")
    if not re.match(r"^https?://[A-Za-z0-9.\-:\[\]]+$", base_url):
        raise DomainError("base_url must look like https://<computer>.<tailnet>.ts.net", status=422,
                          code="bad_base_url")
    code = short_code()
    row = runtime_settings.locked_row(db, ENROLL_KEY, {}, "admin")
    codes = _codes(db)[1]
    expires = _now() + ENROLL_TTL
    codes[_hash(code)] = {"expires": expires.timestamp(), "base_url": base_url, "os": os_name,
                          "connection": connection, "name": name.strip()[:100]}
    row.value = codes
    row.updated_at = func.now()
    db.flush()
    return {"code": code, "expires_at": expires, "base_url": base_url, "os": os_name, "connection": connection}


# Short enough to type on the machine by hand: 8 letters/digits without look-alikes (0/o, 1/l/i), lower case.
# 31^8 ≈ 8.5e11 guesses, single use, 1 hour, behind Tailscale and the wrong-code lockout.
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_LENGTH = 8


def short_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def _norm(code: str) -> str:
    """Short codes are case-insensitive (typed by hand); older long codes are matched exactly."""
    code = (code or "").strip()
    return code.lower() if len(code) == CODE_LENGTH else code


def peek_code(db: Session, code: str) -> dict[str, Any] | None:
    _, codes = _codes(db)
    return codes.get(_hash(_norm(code)))


def use_code(db: Session, code: str) -> dict[str, Any] | None:
    row, codes = _codes(db)
    entry = codes.pop(_hash(_norm(code)), None)
    if entry is not None and row is not None:
        row.value = codes
        row.updated_at = func.now()
        db.flush()
    return entry


# --------------------------------------------------------------------------- setup scripts


def setup_script(db: Session, code: str, kind: str) -> str | None:
    """The script a machine runs to join (kind sh: macOS / Linux, ps1: Windows), with this code filled in."""
    entry = peek_code(db, code)
    if entry is None:
        return None
    code = _norm(code)
    name = "setup-windows.ps1" if kind == "ps1" else "setup-unix.sh"
    text = (SETUP_DIR / name).read_text(encoding="utf-8")
    values = {"AIOPS_URL": entry["base_url"], "AIOPS_CODE": code, "AIOPS_PUBKEY": public_key(),
              "AIOPS_CONNECTION": entry["connection"], "AIOPS_NAME": entry.get("name") or ""}
    for key, value in values.items():
        # Only characters that are safe inside single quotes reach the script (codes are url-safe base64).
        safe = str(value).replace("'", "")
        text = text.replace(f"@@{key}@@", safe)
    return text


def agent_program() -> str:
    return (SETUP_DIR / "machine-agent.py").read_text(encoding="utf-8")


def short_url(base: str, code: str) -> str:
    """The short address to type: /api/m/<code> serves the right script for the code's system."""
    return f"{base}/api/m/{code}"


def one_liners(entry: dict[str, Any], code: str) -> dict[str, str]:
    url = short_url(entry["base_url"], code)
    if entry["os"] == "windows":
        return {"windows": f"irm {url} | iex"}
    return {entry["os"]: f"curl -fsSL {url} | bash"}


# --------------------------------------------------------------------------- machines


def _clean_addresses(values: list[Any]) -> list[str]:
    out: list[str] = []
    for v in values:
        v = str(v or "").strip()
        if v and _HOST.match(v) and v not in out:
            out.append(v)
    return out[:6]


def enroll(db: Session, code: str, report: dict[str, Any]) -> tuple[Machine, str]:
    """A setup script reports the machine. Returns (machine, agent token or "")."""
    entry = use_code(db, code)
    if entry is None:
        raise DomainError("接入码无效或已过期：在平台「算力」页重新生成一条接入命令", status=403, code="bad_code")
    os_name = entry["os"]
    connection = entry["connection"]
    hostname = str(report.get("hostname") or "").strip()[:100]
    name = (entry.get("name") or hostname or f"{os_name}-machine").strip()[:100]
    if not _NAME.match(name):
        name = re.sub(r"[^\w.\-]", "-", name)[:100] or f"{os_name}-machine"
    username = str(report.get("username") or "").strip()
    if connection == "ssh" and not _USER.match(username):
        raise DomainError("username missing or not valid", status=422, code="bad_username")
    host_key = str(report.get("host_key") or "").strip()
    if connection == "ssh":
        host_key = " ".join(host_key.split()[:2])
        if not _HOST_KEY.match(host_key):
            raise DomainError("host_key missing: the SSH server's public host key", status=422, code="bad_host_key")
    addresses = _clean_addresses([report.get("tailscale_ip"), report.get("tailscale_dns"),
                                  *(report.get("addresses") or [])])
    if connection == "ssh" and report.get("same_pc_as_platform"):
        addresses.append("host.docker.internal")
    info = {k: str(report.get(k) or "")[:300] for k in ("hostname", "gpu", "cpu", "memory", "os_version", "shell",
                                                        "tailscale_ip", "tailscale_dns")}
    machine = db.scalar(select(Machine).where(Machine.name == name))
    if machine is None:
        machine = Machine(name=name)
        db.add(machine)
    machine.os = os_name
    machine.connection = connection
    machine.username = username
    machine.port = int(report.get("port") or 22) if connection == "ssh" else 0
    machine.addresses = addresses
    machine.host_key = host_key if connection == "ssh" else ""
    # ADR-204: where this machine reached the platform (its tasks fetch code from there); what agents found on
    # it (机器档案, ADR-203) survives joining again
    info["platform_url"] = str(entry.get("base_url") or "")[:300]
    for keep in ("findings", "hf_relay"):   # ADR-211: the HF relay switch survives joining again too
        if (machine.info or {}).get(keep):
            info[keep] = machine.info[keep]
    machine.info = info
    machine.last_error = ""
    machine.updated_at = func.now()
    token = ""
    if connection == "agent":
        token = secrets.token_urlsafe(32)
        machine.token_hash = _hash(token)
    db.flush()
    return machine, token


def by_agent_token(db: Session, token: str | None) -> Machine | None:
    if not token or len(token) < 20:
        return None
    return db.scalar(select(Machine).where(Machine.connection == "agent", Machine.token_hash == _hash(token)))


def tailscale_address(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return value.endswith(".ts.net")
    return ip in ipaddress.ip_network("100.64.0.0/10") or ip in ipaddress.ip_network("fd7a:115c:a1e0::/48")


# --------------------------------------------------------------------------- dangerous commands

# Commands an agent may only send after the owner pressed 允许 on the terminal page (when the session asks
# for it, the default). Checked on what is typed; a command the owner types himself is never checked.
_DANGER: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+(-[a-zA-Z]*[rRf][a-zA-Z]*\s+)+"), "删除文件（rm -r / -f）"),
    (re.compile(r"(?<![\w\-])(sudo|su|doas)(?=\s|$)"), "用管理员权限运行"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b|Stop-Computer|Restart-Computer", re.I), "关机或重启"),
    (re.compile(r"\bmkfs|\bdd\s+[^\n]*\bof=|\bdiskutil\s+(erase|partition|zero)|\bdiskpart\b|Format-Volume|"
                r"Clear-Disk|\bformat\s+[a-z]:", re.I), "格式化或写磁盘"),
    (re.compile(r"Remove-Item\b[^\n]*-Recurse|\b(rd|rmdir)\s+/s\b|\bdel\s+/[sq]", re.I), "删除文件夹"),
    (re.compile(r"\b(curl|wget|iwr|Invoke-WebRequest|irm|Invoke-RestMethod)\b[^\n]*\|\s*(sudo\s+)?"
                r"(ba|z|)sh\b|\|\s*iex\b", re.I), "下载脚本直接执行"),
    (re.compile(r"\bgit\s+(push\s+[^\n]*(--force|-f\b)|reset\s+--hard|clean\s+-[a-z]*f)"), "改写或丢弃 git 历史"),
    (re.compile(r"\b(kill|pkill|killall)\b[^\n]*(-9|-KILL)|\bkillall\b|Stop-Process\b[^\n]*-Force", re.I),
     "强制结束进程"),
    (re.compile(r"\bchmod\s+(-R\s+)?[0-7]*777\b|\bchown\s+-R\b"), "大范围改权限"),
    (re.compile(r"\b(docker|podman)\s+(system\s+prune|volume\s+(rm|prune))|\bdocker\s+rm\s+-f"), "删除容器数据"),
    (re.compile(r"\b(systemctl|launchctl|sc(\.exe)?)\s+(stop|disable|unload|delete|bootout)\b", re.I),
     "停掉系统服务"),
    (re.compile(r":\(\)\s*\{|\bcrontab\s+-r\b|>\s*/dev/sd[a-z]|\bnvidia-smi\b[^\n]*\s-(r|pl|lgc)\b"),
     "可能损坏系统"),
    (re.compile(r"\b(passwd|ssh-keygen|security\s+delete|authorized_keys)\b"), "改密码或钥匙"),
]


def danger(command: str) -> str:
    """Why a command needs the owner's OK, or "" when it does not."""
    for pattern, why in _DANGER:
        if pattern.search(command or ""):
            return why
    return ""


# --------------------------------------------------------------------------- look-only commands (ADR-203)

# A brainstorm's agents look at the owner's machines; unless the owner allowed changes for that discussion, any
# command that is not clearly look-only waits for his 允许 like a dangerous one. Conservative on purpose: an
# unknown command counts as a change.
_LOOK = {
    "ls", "ll", "la", "dir", "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "sort", "uniq", "cut",
    "tr", "column", "echo", "printf", "pwd", "cd", "which", "whereis", "type", "uname", "hostname", "whoami", "id",
    "groups", "date", "uptime", "nproc", "lscpu", "lsblk", "lspci", "lsusb", "lsmod", "free", "df", "du", "ps",
    "pgrep", "file", "stat", "readlink", "realpath", "basename", "dirname", "env", "printenv", "tree", "jq",
    "md5sum", "sha1sum", "sha256sum", "shasum", "md5", "ldd", "getconf", "locale", "arch", "sw_vers",
    "system_profiler", "vm_stat", "sysctl", "ioreg", "nvidia-smi", "nvcc", "ss", "netstat", "lsof", "history",
    "clear", "true", "test", "[", "xxd", "hexdump", "less", "more", "zcat", "journalctl", "dmesg", "top", "vmstat",
    "iostat", "sensors", "mount", "findmnt", "blkid", "nvtop", "ollama", "brew", "conda", "mamba", "micromamba",
    "pip", "pip3", "git", "docker", "podman", "tailscale", "tmux", "screen", "systemctl", "launchctl", "diskutil",
    "dpkg", "dpkg-query", "rpm", "apt", "apt-cache", "pkg-config", "ldconfig", "ip", "ifconfig", "ping",
    "huggingface-cli", "hf", "ulimit", "set", "command", "nvidia-settings", "find", "sed", "python", "python3",
    "Get-ChildItem", "Get-Content", "Get-Item", "Test-Path", "Select-Object", "Where-Object", "Select-String",
    "Measure-Object", "Sort-Object", "Format-Table", "Format-List", "Out-String", "Write-Output", "Write-Host",
}
# For these tools, only these sub-commands only look (the first word after the tool and its options).
_LOOK_SUB = {
    "ollama": {"list", "ls", "ps", "show", "--version", "-v"},
    "brew": {"list", "ls", "info", "--version", "config", "doctor", "outdated", "search", "--prefix", "leaves", "deps"},
    "conda": {"list", "info", "--version", "-V", "env", "search", "config"},
    "mamba": {"list", "info", "--version", "env"}, "micromamba": {"list", "info", "--version", "env"},
    "pip": {"list", "show", "freeze", "--version", "-V", "check", "config", "debug", "index"},
    "pip3": {"list", "show", "freeze", "--version", "-V", "check", "config", "debug", "index"},
    "git": {"status", "log", "branch", "remote", "diff", "show", "rev-parse", "describe", "--version", "tag",
            "ls-files", "config", "shortlog", "blame", "reflog"},
    "docker": {"ps", "images", "info", "version", "--version", "inspect", "logs", "stats"},
    "podman": {"ps", "images", "info", "version", "--version", "inspect", "logs"},
    "tailscale": {"status", "ip", "version", "netcheck", "whois", "ping"},
    "tmux": {"ls", "list-sessions", "list-windows", "capture-pane", "-V", "has-session"},
    "screen": {"-ls", "-list"},
    "systemctl": {"status", "list-units", "list-unit-files", "is-active", "is-enabled", "show", "--version",
                  "--user"},
    "launchctl": {"list", "print"}, "diskutil": {"list", "info", "apfs"},
    "dpkg": {"-l", "-L", "-s", "--list", "--status", "--listfiles", "-S"},
    "rpm": {"-qa", "-q", "-qi", "-ql"}, "apt": {"list", "show", "policy", "search"},
    "apt-cache": {"policy", "show", "search", "depends", "rdepends"},
    "ip": {"a", "addr", "address", "r", "route", "link", "-br", "-4", "-6", "neigh"},
    "huggingface-cli": {"scan-cache", "env", "whoami", "--version"}, "hf": {"cache", "env", "auth", "--version"},
    "command": {"-v", "-V"}, "set": set(), "ulimit": {"-a"},
}
_PY_LOOK = re.compile(r"^\s*(import [\w., ]+|from [\w.]+ import [\w., *]+|print\(.*\))\s*$")
_REDIRECT = re.compile(r"(?<![<>])>{1,2}(?![&>])(?!\s*/dev/null\b)")


def _strip_quotes(command: str) -> str:
    return re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", "''", command)


def _segment_changes(words: list[str]) -> str:
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):   # FOO=1 cmd
        words = words[1:]
    if not words:
        return ""
    tool = words[0].rsplit("/", 1)[-1]
    if tool in ("time", "nice", "timeout", "stdbuf", "env") and len(words) > 1:
        rest = words[1:]
        while rest and (rest[0].startswith("-") or re.match(r"^[\d.]+[smhd]?$", rest[0]) or "=" in rest[0]):
            rest = rest[1:]
        return _segment_changes(rest) if rest else ""
    args = words[1:]
    if args and args[0] in ("--version", "-V", "version", "--help", "-h") and tool not in ("set",):
        return ""   # any tool: asking its version or help only looks
    if tool not in _LOOK and not (tool.lower().startswith(("get-", "test-"))):
        return f"“{tool}” 不是只看的命令"
    if tool in ("python", "python3"):
        if args[:1] == ["-c"] and len(args) >= 2:
            code = args[1]
            stmts = [x for x in re.split(r"[;\n]", code) if x.strip()]
            if stmts and all(_PY_LOOK.match(x) for x in stmts) and not re.search(
                    r"\b(open|exec|eval|system|remove|unlink|rmtree|write|subprocess|popen|__import__)\b", code):
                return ""
        if args[:2] == ["-m", "pip"] and len(args) > 2 and args[2] in _LOOK_SUB["pip"]:
            return ""
        return "运行 Python 程序"
    if tool == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls") for a in args):
        return "find 带了 -delete / -exec"
    if tool == "sed" and any(a.startswith("-i") or a == "--in-place" for a in args):
        return "sed -i 改文件"
    if tool == "sysctl" and any(a == "-w" or ("=" in a and not a.startswith("-")) for a in args):
        return "改系统参数"
    if tool == "nvidia-smi" and any(re.match(r"^-(pm|pl|r|c|ac|rac|e|am|lgc|rgc|lmc|rmc|mig)$|^--(persistence-mode|"
                                             r"power-limit|gpu-reset|compute-mode|applications-clocks)", a)
                                    for a in args):
        return "改显卡设置"
    if tool == "mount" and args:
        return "挂载磁盘"
    if tool in ("top",) and not any(a in ("-b", "-l", "-n") or a.startswith(("-b", "-l", "-n")) for a in args):
        return ""   # interactive top only looks (q leaves it)
    if tool in _LOOK_SUB:
        allowed = _LOOK_SUB[tool]
        sub = next((a for a in args if not a.startswith("-") or a in allowed), "")
        if tool == "git" and sub == "config" and not any(a in ("--get", "-l", "--list", "--get-all") for a in args):
            return "改 git 配置"
        if tool == "git" and sub in ("branch", "tag", "remote") and any(
                a in ("-d", "-D", "-m", "-M", "add", "remove", "rm", "rename", "set-url", "--delete") for a in args):
            return f"git {sub} 改动"
        if tool in ("conda", "mamba", "micromamba") and sub == "env" and not any(a in ("list", "export") for a in args):
            return "conda env 改动"
        if tool == "conda" and sub == "config" and not any(a in ("--show", "--show-sources", "--get") for a in args):
            return "改 conda 配置"
        if tool == "hf" and sub in ("cache", "auth") and any(a in ("delete", "rm", "prune", "login", "logout")
                                                               for a in args):
            return "hf 改动"
        if sub not in allowed and not (tool in ("set", "ulimit") and not args):
            return f"{tool} {sub}".strip() + " 会改动机器"
    return ""


def _segments(text: str) -> list[list[str]]:
    """The simple commands of a command line, each as its words (quotes honoured, redirections dropped)."""
    import shlex

    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = text.split()   # PowerShell paths with backslashes, an odd quote: plain words
    out: list[list[str]] = [[]]
    skip = False
    for tok in tokens:
        if skip:
            skip = False
            continue
        if tok and set(tok) <= set(";&|"):
            out.append([])
        elif tok and set(tok) <= set("<>&"):
            skip = not tok.endswith("&")   # the target of a redirection (2>&1 has none)
            if out[-1] and out[-1][-1].isdigit():
                out[-1].pop()
        else:
            out[-1].append(tok)
    return [w for w in out if w]


def changes(command: str) -> str:
    """Why a command may change the machine (so a look-only agent must ask first), or "" when it only looks."""
    text = (command or "").strip()
    if not text:
        return ""
    if "`" in text or "$(" in text or "<(" in text:
        return "命令里还嵌着别的命令"
    bare = _strip_quotes(text)
    if _REDIRECT.search(bare):
        return "把输出写进文件"
    if re.search(r"\btee\b(?![^|;&]*/dev/null)", bare):
        return "tee 写文件"
    if re.search(r"(?<!&)&(?!&)\s*$|(?<![&>])&(?![&>])\s*\S", bare):
        return "在后台运行"
    for words in _segments(text):
        why = _segment_changes(words)
        if why:
            return why
    return ""


# --------------------------------------------------------------------------- screen text

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[@-Z\\-_]"
                   r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def plain(text: str) -> str:
    """Terminal output as readable text: colours and cursor codes removed, carriage returns resolved."""
    text = _ANSI.sub("", text.replace("\r\n", "\n"))
    lines = []
    for line in text.split("\n"):
        if "\r" in line:   # progress bars: what is left after the last carriage return
            parts = [p for p in line.split("\r") if p]
            line = parts[-1] if parts else ""
        lines.append(line)
    return "\n".join(lines)
