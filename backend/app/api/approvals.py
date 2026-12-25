from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import DB
from app.models import Approval, Job, Task
from app.schemas import ApprovalOut, ApproveIn, RejectIn
from app.services import tasks as svc

router = APIRouter(prefix="/approvals", tags=["approvals"])


def _out(db: Session, a: Approval) -> ApprovalOut:
    out = ApprovalOut.model_validate(a)
    task = db.get(Task, a.task_id)
    out.task_title = task.title if task else None
    return out


@router.get("", response_model=list[ApprovalOut])
def list_approvals(status: str | None = None, task_id: int | None = None,
                   db: Session = DB) -> list[ApprovalOut]:
    q = select(Approval).order_by(Approval.id.desc()).limit(500)
    if status:
        q = q.where(Approval.status == status)
    if task_id is not None:
        q = q.where(Approval.task_id == task_id)
    rows = list(db.scalars(q))
    keys = {f"delegate:{a.id}": a.id for a in rows if a.status == "pending"}
    deciding = {keys[k] for k in db.scalars(select(Job.dedupe_key).where(
        Job.dedupe_key.in_(keys), Job.status.in_(("queued", "running"))))} if keys else set()
    return [_out(db, a).model_copy(update={"delegated": a.id in deciding}) for a in rows]


@router.post("/{approval_id}/approve", response_model=ApprovalOut)
def approve(approval_id: int, body: ApproveIn, db: Session = DB) -> ApprovalOut:
    return _out(db, svc.approve(db, approval_id, target_hash=body.target_hash, reason=body.reason))


@router.post("/{approval_id}/reject", response_model=ApprovalOut)
def reject(approval_id: int, body: RejectIn, db: Session = DB) -> ApprovalOut:
    return _out(db, svc.reject(db, approval_id, reason=body.reason, rework=body.rework))
