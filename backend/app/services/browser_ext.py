"""ADR-231: the browser extension's sign-in (the calls it makes are in api/extension.py).

The owner never pastes the platform's token into the browser. The extension asks to be connected and shows a
short code; the platform's page (already signed in) shows the same code and the owner clicks 允许; the extension
then gets a token of its own. That token opens only /api/v1/ext/* and can be taken back at any time.

Stored in app_settings, no table of its own: connected browsers with the SHA-256 of their token, and the requests
waiting for the owner with the SHA-256 of their one-off secret. A token is made when the extension collects it, so
the readable one is never written down here."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AppSetting
from app.services.audit import audit
from app.services.errors import DomainError, NotFound

BROWSERS_KEY = "browser_extensions"
PAIRS_KEY = "browser_extension_pairs"
FOLDER = "browser-extension"
EXTENSION_VERSION = "1.9.0"   # as in its manifest.json (a test compares them): an error of an older one is old news
TOKEN_PREFIX = "aox_"
PAIR_TTL = timedelta(minutes=10)
MAX_PAIRS = 10       # anyone who reaches the platform's address may ask, only the owner can allow
MAX_BROWSERS = 20
USED_EVERY = timedelta(hours=1)   # not on every call: open pages refresh when app_settings changes (ws.PARTS)
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _row(session: Session, key: str) -> AppSetting:
    """The setting, locked, made on first use (two first requests at once: one insert wins, both read it)."""
    session.execute(insert(AppSetting).values(key=key, value={}, updated_by="platform")
                    .on_conflict_do_nothing(index_elements=["key"]))
    return session.scalars(select(AppSetting).where(AppSetting.key == key).with_for_update()
                           .execution_options(populate_existing=True)).one()


def _save(session: Session, row: AppSetting, value: dict[str, Any]) -> None:
    row.value = value
    row.updated_at = func.now()
    session.flush()


def _live(value: Any, now: datetime) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in (value or {}).items()
            if isinstance(v, dict) and float(v.get("expires") or 0) > now.timestamp()}


def ask(session: Session, name: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    row = _row(session, PAIRS_KEY)
    pairs = _live(row.value, now)
    if len(pairs) >= MAX_PAIRS:
        raise DomainError("等着连接的浏览器太多了，过 10 分钟再试。", status=429, code="too_many_pairs")
    secret = secrets.token_urlsafe(32)
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
    pairs[_hash(secret)] = {"code": code, "name": name.strip()[:60] or "浏览器", "approved": False,
                            "expires": (now + PAIR_TTL).timestamp()}
    _save(session, row, pairs)
    return {"device_code": secret, "code": code, "expires_at": now + PAIR_TTL}


def approve(session: Session, code: str, actor: str) -> dict[str, Any]:
    row = _row(session, PAIRS_KEY)
    pairs = _live(row.value, datetime.now(UTC))
    code = code.strip().upper()
    key = next((k for k, v in pairs.items() if v["code"] == code), None)
    if key is None:
        raise NotFound("这个连接码不对或已过期，在插件里重新点“连接”。")
    pairs[key] = {**pairs[key], "approved": True, "by": actor}
    _save(session, row, pairs)
    audit(session, action="extension.approve", target_type="extension", target_id=code, actor_id=actor,
          after={"name": pairs[key]["name"]})
    return {"name": pairs[key]["name"]}


def collect(session: Session, device_code: str) -> dict[str, Any]:
    """The extension's question "am I allowed yet?". Once allowed it gets its token, exactly once."""
    row = _row(session, PAIRS_KEY)
    pairs = _live(row.value, datetime.now(UTC))
    pair = pairs.get(_hash(device_code))
    if pair is None:
        raise NotFound("连接请求已过期，重新点“连接”。")
    if not pair.get("approved"):
        return {"status": "waiting", "token": ""}
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    browsers_row = _row(session, BROWSERS_KEY)
    browsers = dict(browsers_row.value or {})
    if len(browsers) >= MAX_BROWSERS:
        raise DomainError("连接的浏览器太多了，先在平台的“浏览器插件”页断开不用的。", status=409,
                          code="too_many_browsers")
    now = datetime.now(UTC).isoformat()
    browsers[uuid.uuid4().hex[:12]] = {"name": pair["name"], "hash": _hash(token), "by": pair.get("by") or "admin",
                                       "created_at": now, "last_used_at": now}
    _save(session, browsers_row, browsers)
    pairs.pop(_hash(device_code))
    _save(session, row, pairs)
    return {"status": "approved", "token": token}


def browser_for(session: Session, token: str | None) -> dict[str, Any] | None:
    if not token or not token.startswith(TOKEN_PREFIX):
        return None
    row = session.get(AppSetting, BROWSERS_KEY)
    digest = _hash(token)   # 256 random bits: comparing hashes in a loop gives nothing away
    found = next(((k, v) for k, v in (row.value or {}).items() if v.get("hash") == digest), None) if row else None
    if found is None:
        return None
    key, browser = found
    now = datetime.now(UTC)
    if now - datetime.fromisoformat(browser["last_used_at"]) > USED_EVERY:
        locked = _row(session, BROWSERS_KEY)
        if key not in (locked.value or {}):   # disconnected meanwhile
            return None
        _save(session, locked, {**locked.value, key: {**browser, "last_used_at": now.isoformat()}})
    return {"id": key, "name": browser["name"], "by": browser["by"]}


def folder() -> str:
    """Where the extension is on the owner's computer: beside projects/ in the install folder."""
    projects = get_settings().quick_projects_host_path.rstrip("\\/")
    cut = max(projects.rfind("\\"), projects.rfind("/"))
    return projects[:cut + 1] + FOLDER if cut >= 0 else f"AIOpsCentre/{FOLDER}"


def overview(session: Session) -> dict[str, Any]:
    browsers = session.get(AppSetting, BROWSERS_KEY)
    pairs = session.get(AppSetting, PAIRS_KEY)
    return {
        "folder": folder(),
        "browsers": [{"id": k, "name": v["name"], "created_at": v["created_at"], "last_used_at": v["last_used_at"]}
                     for k, v in sorted((browsers.value if browsers else {}).items(),
                                        key=lambda kv: str(kv[1]["created_at"]), reverse=True)],
        "waiting": [{"code": v["code"], "name": v["name"]}
                    for v in _live(pairs.value if pairs else {}, datetime.now(UTC)).values() if not v.get("approved")],
    }


def disconnect(session: Session, browser_id: str, actor: str) -> None:
    row = _row(session, BROWSERS_KEY)
    browsers = dict(row.value or {})
    gone = browsers.pop(browser_id, None)
    if gone is None:
        raise NotFound("这个浏览器已经断开了")
    _save(session, row, browsers)
    audit(session, action="extension.disconnect", target_type="extension", target_id=browser_id, actor_id=actor,
          before={"name": gone["name"]})
