"""The PC programs' API: automatic upgrade (ADR-186) and safe rebuild (ADR-206). Their own token
(projects/.aiops-upgrader.json) can only ask whether to upgrade, wait for a quiet moment, check the new version and
report; no other route accepts it."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth import limits
from app.auth.token import bearer
from app.services import drain, proof, upgrade

router = APIRouter(prefix="/upgrader", tags=["upgrader"])


class CheckIn(BaseModel):
    host: str = Field(default="", max_length=100)
    head: str = Field(max_length=64)
    target: str = Field(max_length=64)
    behind: int = Field(default=0, ge=0)
    dirty: bool = False


class ReportIn(BaseModel):
    ok: bool
    from_sha: str = Field(max_length=64)
    to_sha: str = Field(max_length=64)
    stage: str = Field(default="", max_length=40)
    message: str = Field(default="", max_length=2000)
    rolled_back: bool = False
    duration_s: float = 0.0
    log: str = Field(default="", max_length=200_000)


def _check(request: Request, db: Session, authorization: str | None) -> None:
    if not upgrade.token_matches(db, bearer(authorization)):
        limits.record_auth_failure(limits.client_ip(request))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid upgrader token",
                            headers={"WWW-Authenticate": "Bearer"})


@router.post("/check")
def check(body: CheckIn, request: Request, db: Session = DB,
          authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check(request, db, authorization)
    return upgrade.check(db, host=body.host, head=body.head, target=body.target, behind=body.behind,
                         dirty=body.dirty)


@router.post("/report")
def report(body: ReportIn, request: Request, db: Session = DB,
           authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check(request, db, authorization)
    return upgrade.report(db, ok=body.ok, from_sha=body.from_sha, to_sha=body.to_sha, stage=body.stage,
                          message=body.message, rolled_back=body.rolled_back, duration_s=body.duration_s,
                          log_tail=body.log)


# --------------------------------------------------------------------------- ADR-206: safe rebuild (安全重建.cmd)


class DrainIn(BaseModel):
    on: bool = True
    renew: bool = False   # only keep an existing drain going: the owner may have ended it on the banner
    minutes: int = Field(default=15, ge=1, le=240)
    stage: str = Field(default="", max_length=20)
    reason: str = Field(default="", max_length=200)


class SelfcheckIn(BaseModel):
    since: datetime | None = None


class RebuildReportIn(BaseModel):
    ok: bool
    stage: str = Field(default="", max_length=40)
    message: str = Field(default="", max_length=2000)
    rolled_back: bool = False
    db_restored: bool = False
    waited_s: float = 0.0
    downtime_s: float = 0.0
    duration_s: float = 0.0
    log: str = Field(default="", max_length=200_000)


def _viewers() -> dict[int, int]:
    from app.services.terminal_hub import hub

    return hub.viewers()


@router.post("/drain")
def drain_set(body: DrainIn, request: Request, db: Session = DB,
              authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Start (or renew) waiting for a quiet moment, or end it. Answers what the rebuild is still waiting on."""
    _check(request, db, authorization)
    if body.on and body.renew and not drain.active(db):
        pass   # ended by the owner (取消等待) or expired: the script sees active=false and gives up
    elif body.on:
        drain.start(db, minutes=body.minutes, reason=body.reason, by="safe-rebuild")
        if body.stage:
            drain.set_stage(db, body.stage, body.minutes)
    else:
        drain.stop(db, by="safe-rebuild")
    items = drain.waiting(db, live_viewers=_viewers())
    return {"active": drain.active(db), "quiet": not items, "waiting": items, "drain": drain.state(db)}


@router.post("/ci-busy")
def ci_busy(request: Request, db: Session = DB, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Tests running on this PC now (ADR-256): the rebuild waits for them before it asks for a quiet moment."""
    _check(request, db, authorization)
    items = proof.ci_busy(db)
    return {"busy": bool(items), "running": items}


@router.post("/selfcheck")
def selfcheck(body: SelfcheckIn, request: Request, db: Session = DB,
              authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check(request, db, authorization)
    return drain.selfcheck(db, since=body.since)


@router.post("/rebuild-report")
def rebuild_report(body: RebuildReportIn, request: Request, db: Session = DB,
                   authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check(request, db, authorization)
    return drain.report(db, ok=body.ok, stage=body.stage, message=body.message, rolled_back=body.rolled_back,
                        db_restored=body.db_restored, waited_s=body.waited_s, downtime_s=body.downtime_s,
                        duration_s=body.duration_s, log_tail=body.log)
