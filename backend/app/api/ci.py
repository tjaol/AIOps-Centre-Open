"""The local CI agent's API (ADR-154). Its own token (projects/.aiops-ci-agent.json), which can only take a
queued CI run, download that commit as a git bundle and report the result: no other route accepts it, and
the admin token is not needed on the owner's WSL."""

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.auth import limits
from app.auth.token import bearer
from app.services import proof

router = APIRouter(prefix="/ci", tags=["ci"])


class ClaimIn(BaseModel):
    runner: str = Field(default="local", max_length=100)
    env: str = Field(default="", max_length=300)


class ResultIn(BaseModel):
    passed: bool
    exit_code: int | None = None
    log: str = Field(default="", max_length=2_000_000)
    runner: str = Field(default="", max_length=100)
    duration_s: float = 0.0
    attempt: int | None = None   # from the claim: a result of an earlier, superseded claim is refused
    load: dict[str, Any] | None = None   # how busy the machine was (ADR-167): CPUs, runs at once, load average



def _check(request: Request, db: Session, authorization: str | None) -> None:
    if not proof.token_matches(db, bearer(authorization)):
        limits.record_auth_failure(limits.client_ip(request))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid CI agent token",
                            headers={"WWW-Authenticate": "Bearer"})


@router.get("/ping")
def ping(request: Request, db: Session = DB, authorization: str | None = Header(default=None),
         runner: str = "", env: str = "", started: bool = False) -> dict[str, Any]:
    """The agent's connection check: is the token right, and how many runs are waiting."""
    _check(request, db, authorization)
    proof.agent_seen(db, runner, env)
    requeued = proof.agent_restarted(db, runner) if started else 0   # its earlier runs died with it
    return {"ok": True, "queued": proof.queued_count(db), "requeued": requeued}


@router.post("/claim", responses={204: {"description": "nothing to run"}})
def claim(body: ClaimIn, request: Request, db: Session = DB,
          authorization: str | None = Header(default=None)) -> Any:
    _check(request, db, authorization)
    job = proof.claim(db, body.runner, body.env)
    return job if job is not None else Response(status_code=204)


@router.get("/runs/{run_id}/bundle")
def run_bundle(run_id: str, request: Request, db: Session = DB,
               authorization: str | None = Header(default=None)) -> Response:
    _check(request, db, authorization)
    return Response(content=proof.bundle(db, run_id), media_type="application/octet-stream")


@router.post("/runs/{run_id}/result")
def run_result(run_id: str, body: ResultIn, request: Request, db: Session = DB,
               authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check(request, db, authorization)
    return proof.report(db, run_id, passed=body.passed, exit_code=body.exit_code, log_text=body.log,
                        runner=body.runner, duration_s=body.duration_s, attempt=body.attempt,
                        load=body.load)
