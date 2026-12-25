from collections.abc import Iterator

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db import get_sessionmaker


def get_db() -> Iterator[Session]:
    """One transaction per request. Use through `DB` below, never bare DB: a bare
    yield dependency commits only after the response has been sent, so a client that acts on the
    response at once (create, then start) could find nothing yet."""
    session = get_sessionmaker()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# scope="function": commit (or roll back) as soon as the endpoint returns, before the response goes out.
DB = Depends(get_db, scope="function")
