import asyncio
import shutil
from typing import Any


async def cli_version(binary: str) -> dict[str, Any]:
    path = shutil.which(binary)
    if not path:
        return {"status": "not_installed", "detail": f"`{binary}` not found on PATH of the worker"}
    proc = await asyncio.create_subprocess_exec(
        path, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
    return {"status": "installed", "detail": (out or err).decode(errors="ignore").strip()[:200]}
