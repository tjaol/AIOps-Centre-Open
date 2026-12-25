"""Login for optional multi-user mode, and user management (ADR-039)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth import limits
from app.auth import users as accounts
from app.config import get_settings
from app.models import User
from app.schemas import AuthConfigOut, LoginIn, LoginOut, MeOut, PasswordChangeIn, UserIn, UserOut, UserPatch
from app.services.audit import audit
from app.services.errors import Conflict, Invalid, NotFound

public = APIRouter(prefix="/auth", tags=["auth"])
router = APIRouter(tags=["auth"])


@public.get("/config", response_model=AuthConfigOut)
def auth_config() -> AuthConfigOut:
    return AuthConfigOut(multi_user=get_settings().multi_user_enabled)


@public.post("/login", response_model=LoginOut)
def login(body: LoginIn, request: Request, db: Session = DB) -> LoginOut:
    host = limits.client_ip(request)
    if not get_settings().multi_user_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "multi-user login is off; use the admin token")
    if limits.locked_out(host):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many failed logins, try again later")
    result = accounts.login(db, body.username, body.password)
    if result is None:
        limits.record_auth_failure(host)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong username or password")
    token, sess, user = result
    audit(db, action="auth.login", target_type="user", target_id=user.id, actor_id=f"user:{user.username}",
          ip=host or "")
    return LoginOut(token=token, expires_at=sess.expires_at, user=UserOut.model_validate(user))


@router.get("/auth/me", response_model=MeOut)
def me(request: Request, db: Session = DB) -> MeOut:
    p = request.state.principal
    user = db.get(User, p.user_id) if p.user_id else None
    return MeOut(role=p.role, actor=p.actor, user=UserOut.model_validate(user) if user else None,
                 multi_user=get_settings().multi_user_enabled)


@router.post("/auth/logout", status_code=204)
def logout(request: Request, db: Session = DB) -> None:
    p = request.state.principal
    if p.session_id:
        accounts.revoke(db, p.session_id)


@router.post("/auth/password", status_code=204)
def change_password(body: PasswordChangeIn, request: Request, db: Session = DB) -> None:
    """A signed-in user changes their own password; their other sessions are signed out (ADR-043)."""
    p = request.state.principal
    user = db.get(User, p.user_id) if p.user_id else None
    if user is None:
        raise Invalid("only user accounts have a password; the admin token is set in .env")
    if not accounts.verify_password(body.current_password, user.password_hash):
        host = limits.client_ip(request)
        limits.record_auth_failure(host)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "current password is wrong")
    user.password_hash = _password(body.new_password)
    accounts.revoke_all(db, user.id, keep=p.session_id)
    audit(db, action="user.password_change", target_type="user", target_id=user.id)


@router.get("/users", response_model=list[UserOut])
def list_users(db: Session = DB) -> list[UserOut]:
    return [UserOut.model_validate(u) for u in db.scalars(select(User).order_by(User.id))]


def _password(value: str) -> str:
    try:
        accounts.check_new_password(value)
    except ValueError as exc:
        raise Invalid(str(exc)) from exc
    return accounts.hash_password(value)


@router.post("/users", response_model=UserOut, status_code=201)
def create_user(body: UserIn, db: Session = DB) -> UserOut:
    user = User(username=body.username, display_name=body.display_name, role=body.role,
                password_hash=_password(body.password))
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        raise Conflict(f"username {body.username} is taken", code="conflict") from exc
    audit(db, action="user.create", target_type="user", target_id=user.id,
          after={"username": user.username, "role": user.role})
    return UserOut.model_validate(user)


@router.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: int, request: Request, db: Session = DB) -> None:
    """Remove an account (ADR-129). Not yourself, and not the last enabled admin; the audit log keeps its history."""
    user = db.get(User, user_id)
    if user is None:
        raise NotFound("user not found")
    if request.state.principal.user_id == user.id:
        raise Conflict("you cannot delete the account you are signed in with", code="self_delete")
    if user.role == "admin" and user.enabled:
        others = db.scalar(select(func.count()).select_from(User).where(
            User.role == "admin", User.enabled.is_(True), User.id != user.id))
        if not others:
            raise Conflict("this is the last enabled admin account; make another admin first", code="last_admin")
    accounts.revoke_all(db, user.id)
    audit(db, action="user.delete", target_type="user", target_id=user.id,
          before={"username": user.username, "role": user.role, "display_name": user.display_name})
    db.delete(user)


@router.patch("/users/{user_id}", response_model=UserOut)
def patch_user(user_id: int, body: UserPatch, db: Session = DB) -> UserOut:
    user = db.get(User, user_id)
    if user is None:
        raise NotFound("user not found")
    before = {"role": user.role, "enabled": user.enabled, "display_name": user.display_name}
    changes = body.model_dump(exclude_unset=True)
    if "password" in changes:
        user.password_hash = _password(changes.pop("password"))
        accounts.revoke_all(db, user.id)
    for key, value in changes.items():
        setattr(user, key, value)
    if ("enabled" in changes and not user.enabled) or "role" in changes:
        accounts.revoke_all(db, user.id)  # a disabled or re-roled user logs in again
    audit(db, action="user.update", target_type="user", target_id=user.id, before=before,
          after=body.model_dump(exclude_unset=True, exclude={"password"}))
    return UserOut.model_validate(user)
