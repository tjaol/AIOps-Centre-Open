"""Rate limits and Idempotency-Key replay (spec §12, ADR-029).

Both are middleware so they cover every endpoint, including ones added later.

- Requests per minute per client address (RATE_LIMIT_PER_MINUTE, 0 = off) -> 429.
- AUTH_FAILURE_LIMIT failed logins from one address within 10 minutes lock it out for 10 minutes,
  even with the right token afterwards, so a token cannot be guessed by trying many.
- A POST/PATCH/PUT/DELETE with an `Idempotency-Key` header runs once; repeating it with the same
  key and the same body returns the first response (header `Idempotent-Replay: true`), with a
  different body it is refused (422), and while the first is still running it is refused (409).
  Records are kept 24 hours.

Counters live in memory: there is one API process (ADR-003), and a restart only resets them.
"""

from __future__ import annotations

import hashlib
import ipaddress
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import get_settings
from app.db import session_scope
from app.models import IdempotencyRecord

AUTH_WINDOW = 600.0
WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}
IDEMPOTENCY_TTL = timedelta(hours=24)
PENDING_STALE = timedelta(minutes=10)


class _Windows:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def add(self, key: str, now: float) -> None:
        with self._lock:
            self._hits[key].append(now)

    def count(self, key: str, window: float, now: float) -> int:
        with self._lock:
            q = self._hits.get(key)
            if not q:
                return 0
            while q and q[0] <= now - window:
                q.popleft()
            if not q:
                del self._hits[key]
                return 0
            return len(q)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


requests = _Windows()
auth_failures = _Windows()


def client_key(host: str | None) -> str:
    return host or "unknown"


def _is_internal(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def client_ip(request: Request) -> str | None:
    """The real visitor's address, for rate limits and login lockouts (ADR-125).

    Behind the web container's nginx every request reaches the API from nginx's own address, so
    counting by `request.client.host` would make one stranger's failed logins lock everyone out.
    nginx resolves the visitor (trusting X-Forwarded-For only from internal hops such as
    `tailscale serve` or Docker's gateway) and overwrites X-Real-IP with it. That header is believed
    only when the request itself comes from an internal address, i.e. from nginx, never from outside.
    """
    peer = request.client.host if request.client else None
    real = request.headers.get("x-real-ip", "").strip()
    if real and _is_internal(peer):
        try:
            return str(ipaddress.ip_address(real))
        except ValueError:
            pass
    return peer


def locked_out(host: str | None) -> bool:
    limit = get_settings().auth_failure_limit
    return bool(limit) and auth_failures.count(client_key(host), AUTH_WINDOW, time.monotonic()) >= limit


def record_auth_failure(host: str | None) -> None:
    auth_failures.add(client_key(host), time.monotonic())


def reset() -> None:
    requests.reset()
    auth_failures.reset()


def _too_many(detail: str, retry_after: int) -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": detail, "code": "rate_limited"},
                        headers={"Retry-After": str(retry_after)})


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if not request.url.path.startswith("/api/v1/") or request.url.path == "/api/v1/health":
            return await call_next(request)
        host = client_ip(request)
        if locked_out(host):
            return _too_many("too many failed logins from this address; try again in 10 minutes", 600)
        limit = get_settings().rate_limit_per_minute
        if limit:
            now = time.monotonic()
            key = client_key(host)
            if requests.count(key, 60.0, now) >= limit:
                return _too_many("too many requests; slow down", 60)
            requests.add(key, now)
        return await call_next(request)


def _hash(*parts: str | bytes) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode() if isinstance(part, str) else part)
        h.update(b"\0")
    return h.hexdigest()


class IdempotencyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        key = request.headers.get("idempotency-key")
        if not key or request.method not in WRITE_METHODS:
            return await call_next(request)
        if len(key) > 200:
            return JSONResponse(status_code=422, content={"detail": "Idempotency-Key too long", "code": "invalid"})
        body = await request.body()
        # Scoped by token so two users never share keys; the token itself is never stored.
        key_hash = _hash(request.headers.get("authorization", ""), request.method, request.url.path, key)
        req_hash = _hash(body, request.url.query)
        with session_scope() as s:
            s.execute(delete(IdempotencyRecord).where(
                IdempotencyRecord.created_at < datetime.now(UTC) - IDEMPOTENCY_TTL))
            existing = s.get(IdempotencyRecord, key_hash)
            if existing is not None:
                if existing.request_hash != req_hash:
                    return JSONResponse(status_code=422, content={
                        "detail": "Idempotency-Key reused with a different request", "code": "idempotency_mismatch"})
                stale = existing.created_at < datetime.now(UTC) - PENDING_STALE
                if existing.status_code is None and stale:
                    s.delete(existing)  # the first request died with its process; run it again
                    existing = None
                elif existing.status_code is None:
                    return JSONResponse(status_code=409, content={
                        "detail": "the first request with this Idempotency-Key is still running",
                        "code": "idempotency_in_progress"})
                else:
                    return Response(content=existing.response_body, status_code=existing.status_code,
                                    media_type="application/json", headers={"Idempotent-Replay": "true"})
        try:
            with session_scope() as s:
                s.add(IdempotencyRecord(key_hash=key_hash, request_hash=req_hash))
        except IntegrityError:
            return JSONResponse(status_code=409, content={
                "detail": "the first request with this Idempotency-Key is still running",
                "code": "idempotency_in_progress"})
        response = await call_next(request)
        chunks = [chunk async for chunk in response.body_iterator]  # type: ignore[attr-defined]
        content = b"".join(c if isinstance(c, bytes) else c.encode() for c in chunks)
        with session_scope() as s:
            rec = s.get(IdempotencyRecord, key_hash)
            if rec is not None:
                if response.status_code >= 500 or response.status_code in (401, 403, 429):
                    # Not a result worth replaying: let the client try again with the same key.
                    s.delete(rec)
                else:
                    rec.status_code = response.status_code
                    rec.response_body = content.decode(errors="replace")
        headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
        return Response(content=content, status_code=response.status_code, headers=headers,
                        media_type=response.media_type)
