#!/usr/bin/env python3
"""Shell scripts must also run on the Mac's own bash 3.2 (macOS never ships a newer one).

Bash 3.2 breaks where bash 4/5 (Linux, WSL, CI) works, so these errors only show up on the Mac:
  - under `set -u` an EMPTY array expanded as "${a[@]}" / "${a[*]}" stops the script with
    "a[@]: unbound variable" (task #44, Dec 14, running CI on the Mac).
    Write ${a[@]+"${a[@]}"} (expands to nothing when empty) and "${a[*]-}"; "${#a[@]}" is fine.
  - `$NAME` right before a non-ASCII character (Chinese text) reads the UTF-8 bytes as part of the name
    ("KIND�: unbound variable", PR 118). Write ${NAME}.
  - bash 4+ only: declare/local -A, -n (namerefs), mapfile / readarray, ${x,,} ${x^^}, |&, &>>, coproc,
    wait -n, ;& and ;;&.

Usage: python3 scripts/bash32-lint.py [files...]   (no files: every tracked *.sh and *.command)
Exit 1 with file:line: reason for each problem. Stdlib only, so it runs anywhere CI runs.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ARRAY = re.compile(r"\$\{(#?)([A-Za-z_][A-Za-z0-9_]*)\[([@*])\]")
NAME_BEFORE_UTF8 = re.compile(r"(?<!\\)\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7F])")
BASH4 = [
    (re.compile(r"\b(declare|local|typeset)\s+-[a-zA-Z]*[An]"), "declare -A / -n need bash 4"),
    (re.compile(r"(^|[\s;&|(])(mapfile|readarray)\b"), "mapfile / readarray need bash 4"),
    (re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?(,,?|\^\^?)\}"), "${x,,} / ${x^^} need bash 4"),
    (re.compile(r"\|&"), "|& needs bash 4 (write 2>&1 |)"),
    (re.compile(r"&>>"), "&>> needs bash 4 (write >>f 2>&1)"),
    (re.compile(r"(^|[\s;&|(])coproc\b"), "coproc needs bash 4"),
    (re.compile(r"\bwait\s+-n\b"), "wait -n needs bash 4.3"),
    (re.compile(r";;&|;&\s*$"), ";& and ;;& need bash 4"),
]


def _code(line: str) -> str:
    """The line without a trailing comment and with the inside of '...' blanked out (no expansion happens there).
    A # starts a comment at the start of a word, outside quotes; good enough for our scripts."""
    out, quote, escaped = [], "", False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
        elif quote == "'":
            if ch == "'":
                quote = ""
            else:
                out.append(" ")
                continue
        elif ch == "\\":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t;"):
            break
        out.append(ch)
    return "".join(out)


def _end_of_expansion(text: str, start: int) -> int:
    """Index just past the } that closes the ${ at start (nested ${...} counted)."""
    depth, i = 0, start
    while i < len(text):
        if text.startswith("${", i):
            depth += 1
            i += 2
            continue
        if text[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def check_text(text: str) -> list[tuple[int, str]]:
    problems: list[tuple[int, str]] = []
    for n, raw in enumerate(text.splitlines(), 1):
        if raw.lstrip().startswith("#"):
            continue
        line = _code(raw)
        pos = 0
        while (m := ARRAY.search(line, pos)) is not None:
            after = line[m.end():]
            guarded = m.group(1) == "#" or after.startswith(("+", "-", ":+", ":-"))
            if not guarded:
                name, kind = m.group(2), m.group(3)
                fix = f'${{{name}[@]+"${{{name}[@]}}"}}' if kind == "@" else f'"${{{name}[*]-}}"'
                problems.append((n, f"${{{name}[{kind}]}} stops bash 3.2 under set -u when the array is empty: "
                                    f"write {fix}"))
                pos = m.end()
            else:
                pos = _end_of_expansion(line, m.start())  # skip the inner "${a[@]}" of ${a[@]+"${a[@]}"}
        for m in NAME_BEFORE_UTF8.finditer(line):
            problems.append((n, f"{m.group(0)} right before non-ASCII text: bash 3.2 reads the UTF-8 bytes as part "
                                f"of the name, write ${{{m.group(0)[1:]}}}"))
        for rx, why in BASH4:
            if rx.search(line):
                problems.append((n, why))
    return problems


def tracked_scripts() -> list[Path]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "*.sh", "*.command"],
                         capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode().split("\0") if p]


def main(argv: list[str]) -> int:
    files = [Path(a) for a in argv] or tracked_scripts()
    bad = 0
    for f in files:
        for n, why in check_text(f.read_text(encoding="utf-8")):
            print(f"{f.relative_to(ROOT) if f.is_relative_to(ROOT) else f}:{n}: {why}")
            bad += 1
    if bad:
        print(f"{bad} problem(s) for the Mac's bash 3.2 (see scripts/bash32-lint.py)")
        return 1
    print(f"bash 3.2 lint: {len(files)} scripts ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
