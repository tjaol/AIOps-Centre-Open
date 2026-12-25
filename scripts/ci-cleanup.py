#!/usr/bin/env python3
"""Remove what an interrupted local CI run left in Docker (ADR-242). Called by scripts/ci.sh before it starts.

scripts/ci-stack.sh and scripts/ci.sh clean up after themselves, but not when WSL or the PC stops in the middle.
Docker Desktop then starts the test platform again (restart: unless-stopped) and it runs on for ever.

It only touches names those two scripts make up, `aiops-ci-stack-<n>-<n>` and `aiops-ci-pg-<n>-<n>`, and only
when nobody can still be using them:
  - ci-stack.sh holds a lock on ~/.cache/aiops-ci-stacks/<name> while it runs: lock held = in use, never touched;
    the file is there but the lock is free = that run is gone, removed right away;
  - no such file (another user, another WSL distribution, an older version): only when older than 3 hours. A run
    is stopped after 60 minutes.
The installed platform (aiops-centre) never matches. Always exits 0: a failed clean-up must not turn CI red.

  python3 scripts/ci-cleanup.py --dry-run   only say what would be removed
"""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

STACK = re.compile(r"aiops-ci-stack-[0-9]+-[0-9]+")
PG = re.compile(r"aiops-ci-pg-[0-9]+-[0-9]+")
VOLUMES = ("pgdata", "workspaces", "codex-home", "claude-home")   # as in scripts/ci-stack.sh
OLD = timedelta(hours=3)
LOCKS = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "aiops-ci-stacks"
PROJECT = "com.docker.compose.project"


def docker(*args: str) -> list[str]:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120, check=True).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def when(text: str) -> datetime:
    """Docker's times: 2026-12-22T16:20:00.123456789Z, 2026-12-22T16:20:00Z, ...+01:00."""
    got = datetime.fromisoformat(re.sub(r"\.(\d{1,6})\d*", r".\1", text).replace("Z", "+00:00"))
    return got if got.tzinfo else got.replace(tzinfo=UTC)


def lock_state(name: str) -> str:
    """"held", "free" (the run that made it is gone) or "none" (nothing known here)."""
    try:
        with open(LOCKS / name) as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "held"
            return "free"
    except FileNotFoundError:
        return "none"


def created(kind: str, ids: list[str]) -> list[datetime]:
    field = "{{.CreatedAt}}" if kind == "volume" else "{{.Created}}"
    return [when(line) for line in docker(kind, "inspect", "-f", field, *ids)] if ids else []


def gone(name: str, born: list[datetime], now: datetime) -> bool:
    state = lock_state(name)
    if state != "none":
        return state == "free"
    # The youngest part counts. Nothing but an image left: the run removes its volumes before its image.
    return not born or now - max(born) > OLD


def main() -> int:
    dry = "--dry-run" in sys.argv[1:]
    now = when(docker("info", "--format", "{{.SystemTime}}")[0])   # Docker's own clock, which made the times
    # Images first: a run makes its volumes before its image, so an image seen here without volumes below is
    # never one of a run that is just starting.
    images = [i for i in docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}")
              if i.endswith("-backend:ci") and STACK.fullmatch(i.removesuffix("-backend:ci"))]
    volumes = [v for v in docker("volume", "ls", "--format", "{{.Name}}")
               if STACK.fullmatch(v.rpartition("_")[0]) and v.rpartition("_")[2] in VOLUMES]
    containers: dict[str, list[str]] = {}
    for line in docker("ps", "-a", "--no-trunc", "--filter", f"label={PROJECT}", "--format",
                       '{{.ID}} {{.Label "' + PROJECT + '"}}'):
        cid, _, project = line.partition(" ")
        if STACK.fullmatch(project):
            containers.setdefault(project, []).append(cid)
    names = {i.removesuffix("-backend:ci") for i in images} | {v.rpartition("_")[0] for v in volumes} | set(containers)
    for name in sorted(names):
        cids, vols = containers.get(name, []), [v for v in volumes if v.rpartition("_")[0] == name]
        try:
            if not gone(name, created("container", cids) + created("volume", vols), now):
                print(f"  {name}: may still be in use, left alone")
                continue
            print(f"  {name}: left by an interrupted run, {'would be ' if dry else ''}removed")
            if dry:
                continue
            if cids:
                docker("rm", "-f", *cids)
            nets = docker("network", "ls", "-q", "--filter", f"label={PROJECT}={name}")
            if nets:
                docker("network", "rm", *nets)
            if vols:
                docker("volume", "rm", *vols)
            if f"{name}-backend:ci" in images:
                docker("image", "rm", "-f", f"{name}-backend:ci")
            (LOCKS / name).unlink(missing_ok=True)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f"  {name}: could not clean up: {getattr(exc, 'stderr', '') or exc}")
    for name in docker("ps", "-a", "--filter", "name=aiops-ci-pg-", "--format", "{{.Names}}"):
        try:
            if PG.fullmatch(name) and now - created("container", [name])[0] > OLD:
                print(f"  {name}: left by an interrupted run, {'would be ' if dry else ''}removed")
                if not dry:
                    docker("rm", "-f", name)
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f"  {name}: could not clean up: {getattr(exc, 'stderr', '') or exc}")
    return 0


if __name__ == "__main__":
    try:
        main()
    except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
        print(f"  clean-up of earlier runs skipped: {getattr(exc, 'stderr', '') or exc}")
    sys.exit(0)
