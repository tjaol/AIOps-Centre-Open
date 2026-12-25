"""Named accounts and login sessions (ADR-039). Standard library only.

Passwords: scrypt (n=2^14, r=8, p=1, 16-byte salt), stored as `scrypt$n$r$p$salt$hash` (base64).
Session tokens: `aos_` + 32 random bytes; only their SHA-256 is stored, so a database dump cannot log in.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, UserSession

TOKEN_PREFIX = "aos_"
MIN_PASSWORD = 12
USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "$".join(["scrypt", str(_N), str(_R), str(_P), base64.b64encode(salt).decode(),
                     base64.b64encode(digest).decode()])


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


# Spent on unknown usernames too, so a login does not reveal which usernames exist by its timing.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"password must be at least {MIN_PASSWORD} characters")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Principal:
    role: str          # admin / operator / observer
    actor: str         # what audit logs and approvals record: "admin", "observer" or "user:<name>"
    user_id: int | None = None
    session_id: int | None = None


def login(db: Session, username: str, password: str) -> tuple[str, UserSession, User] | None:
    user = db.scalar(select(User).where(User.username == username.strip().lower()))
    if user is None or not user.enabled:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, user.password_hash):
        return None
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    sess = UserSession(token_hash=_token_hash(token), user_id=user.id,
                       expires_at=_now() + timedelta(hours=get_settings().session_ttl_hours))
    db.add(sess)
    user.last_login_at = _now()
    db.flush()
    return token, sess, user


def principal_for_session(db: Session, token: str) -> Principal | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    sess = db.scalar(select(UserSession).where(UserSession.token_hash == _token_hash(token)))
    if sess is None or sess.revoked_at is not None or sess.expires_at <= _now():
        return None
    user = db.get(User, sess.user_id)
    if user is None or not user.enabled:
        return None
    return Principal(role=user.role, actor=f"user:{user.username}", user_id=user.id, session_id=sess.id)


def revoke(db: Session, session_id: int) -> None:
    sess = db.get(UserSession, session_id)
    if sess is not None and sess.revoked_at is None:
        sess.revoked_at = _now()


def revoke_all(db: Session, user_id: int, keep: int | None = None) -> None:
    for sess in db.scalars(select(UserSession).where(UserSession.user_id == user_id,
                                                      UserSession.revoked_at.is_(None))):
        if sess.id != keep:
            sess.revoked_at = _now()
