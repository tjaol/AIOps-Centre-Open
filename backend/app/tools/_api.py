"""Tiny HTTP client for the platform's own API, used by the command-line tools.

They run inside the api container (`docker compose exec api python -m app.tools....`), so they
need nothing installed on the Mac and read ADMIN_TOKEN from the container environment."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get("AIOPS_API", "http://127.0.0.1:8000/api/v1")


class ApiError(RuntimeError):
    pass


def call(method: str, path: str, body: Any = None, timeout: float = 120) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={
        "Authorization": f"Bearer {os.environ.get('ADMIN_TOKEN', '')}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise ApiError(f"{method} {path} -> {exc.code}: {exc.read().decode(errors='ignore')[:500]}") from exc
    return json.loads(raw) if raw else None
