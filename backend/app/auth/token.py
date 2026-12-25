"""Login and access checks (ADR-006, ADR-026, ADR-039). Bearer tokens only, no cookies, so no CSRF surface.

Roles:
  admin     ADMIN_TOKEN, or a user with role admin: everything
  operator  a user with role operator (multi-user mode only): everything except the admin-only routes below
  observer  OBSERVER_TOKEN, or a user with role observer: GET requests and the live event stream only;
            any other method is refused with 403, whatever the endpoint.

With MULTI_USER_ENABLED off (the default) only the two tokens exist, exactly as before.
"""

from __future__ import annotations

import hmac
import re
from contextvars import ContextVar

from fastapi import Header, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.auth import limits
from app.auth.users import Principal, principal_for_session
from app.config import get_settings
from app.db import session_scope
from app.services import idle

READ_METHODS = {"GET", "HEAD", "OPTIONS"}
# Changes only an admin may make (method, path under /api/v1). Everything else an operator may do.
ADMIN_ONLY = [
    # Any method, reads included: accounts, and the audit log export (who did what, before/after values).
    # Browse lists the user's own folders (ADR-125).
    # ADR-201: the owner's machines and their terminals are a shell on his own computers: admin only, reads too.
    (None, re.compile(r"^/(users|audit|machines|terminals|browser-extension)(/|$)|^/projects/browse$")),
    ("PATCH", re.compile(r"^/agents/")),
    ("POST", re.compile(r"^/agents$")),
    ("DELETE", re.compile(r"^/agents/")),
    # Project settings decide what runs on the worker (test command) and where code is pushed.
    ("POST", re.compile(r"^/projects$")),
    ("PATCH", re.compile(r"^/projects/")),
    ("DELETE", re.compile(r"^/projects/")),
    ("POST", re.compile(r"^/projects/\d+/proof")),   # ADR-154: creates GitHub repositories
    ("PATCH", re.compile(r"^/settings$")),
    ("PUT", re.compile(r"^/phone-access$")),   # ADR-145
    ("PUT", re.compile(r"^/push/webhook$")),   # ADR-146
    ("POST", re.compile(r"^/maintenance/")),
    ("POST", re.compile(r"^/self-repair/")),   # ADR-253: starts work on the platform's own code
    ("POST", re.compile(r"^/system/drain/")),   # ADR-206
    ("POST", re.compile(r"^/demo/")),
    ("POST", re.compile(r"^/incubator/")),     # ADR-148
    ("PATCH", re.compile(r"^/incubator/")),
    ("PUT", re.compile(r"^/incubator/")),
    ("PUT", re.compile(r"^/brainstorms/\d+/machines$")),   # ADR-203: lets agents into the owner's machines
    ("POST", re.compile(r"^/brainstorms/\d+/to-project$")),   # ADR-231: makes a project and its folder
    ("PUT", re.compile(r"^/videos/cookies$")),   # ADR-209: the owner's site logins
    ("DELETE", re.compile(r"^/videos/cookies$")),
    ("POST", re.compile(r"^/videos/\d+/(to-project|attach)$")),   # writes into project folders
]

# Who is making the current request; audit logs and approvals read it (default: the admin token).
current_actor: ContextVar[str] = ContextVar("current_actor", default="admin")


def _lookup(token: str | None) -> Principal | None:
    s = get_settings()
    if not token:
        return None
    if hmac.compare_digest(token, s.admin_token):
        return Principal(role="admin", actor="admin")
    if s.observer_token and len(s.observer_token) >= 16 and hmac.compare_digest(token, s.observer_token):
        return Principal(role="observer", actor="observer")
    if s.multi_user_enabled:
        with session_scope() as db:
            return principal_for_session(db, token)
    return None


def role_for(token: str | None) -> str | None:
    p = _lookup(token)
    return p.role if p else None


def token_ok(token: str | None) -> bool:
    return _lookup(token) is not None


def bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


# Any signed-in user may do these to their own session or account, whatever their role (ADR-043).
SELF_SERVICE = {("POST", "/auth/logout"), ("POST", "/auth/password"),
                ("POST", "/system/presence"),    # ADR-254: somebody is at the page
                ("POST", "/client-errors")}   # ADR-253: what broke in their page


def allowed(principal: Principal, method: str, path: str) -> bool:
    if principal.role == "admin" or (method, path) in SELF_SERVICE:
        return True
    if method in READ_METHODS and not ADMIN_ONLY[0][1].match(path):
        return True
    if principal.role == "observer":
        return False
    return not any((m is None or m == method) and rx.match(path) for m, rx in ADMIN_ONLY)


async def require_auth(request: Request, authorization: str | None = Header(default=None)) -> str:
    # Async on purpose: the context variable set here is then visible to the (threadpool) endpoint.
    principal = await run_in_threadpool(_lookup, bearer(authorization))
    if principal is None:
        limits.record_auth_failure(limits.client_ip(request))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing token",
                            headers={"WWW-Authenticate": "Bearer"})
    path = request.url.path.removeprefix("/api/v1")
    if not allowed(principal, request.method, path):
        if principal.role == "observer":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "observers are read-only (只读观察者不能修改)")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only an admin can do this (只有管理员可以操作)")
    request.state.role = principal.role
    request.state.principal = principal
    current_actor.set(principal.actor)
    # ADR-254: a change is a person at work (pages also say so themselves). An error report is not.
    if request.method not in READ_METHODS and path != "/client-errors" and get_settings().background_loops:
        await run_in_threadpool(idle.watch.person)
    return principal.role
