from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

from app.auth.token import current_actor
from app.models import AuditLog


def audit(
    session: Session,
    *,
    action: str,
    target_type: str,
    target_id: str | int,
    actor_type: str = "user",
    actor_id: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    run_id: int | None = None,
    ip: str = "",
) -> None:
    session.add(
        AuditLog(
            actor_type=actor_type,
            actor_id=actor_id or current_actor.get(),
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            before_json=jsonable_encoder(before) if before is not None else None,
            after_json=jsonable_encoder(after) if after is not None else None,
            run_id=run_id,
            ip=ip,
        )
    )
