import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import (
    agents,
    approvals,
    auth,
    brainstorm,
    ci,
    conversations,
    desk,
    extension,
    incubator,
    learning,
    machines,
    projects,
    runs,
    system,
    tasks,
    upgrader,
    videos,
    ws,
)
from app.auth.limits import IdempotencyMiddleware, RateLimitMiddleware
from app.auth.token import require_auth
from app.config import get_settings
from app.db import session_scope
from app.services import cpuwatch, delivery, distill, errwatch, localcopy, proof, release_check, selfrepair, upgrade
from app.services.errors import DomainError
from app.services.seed import seed_agents

API = "/api/v1"


def _local_folders_loop() -> None:
    """Keep kickoff copies and every project's code/ folder up to date (ADR-125). The api is the only
    container that sees the user's folders, so this runs here, not in the worker."""
    from app.services import idle

    while True:
        try:
            localcopy.refresh_all()
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("updating the project folders failed")
        idle.watch.nap_thread(15, "folders")


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stopping = threading.Event()
        with errwatch.watching("api"):   # ADR-253: from here on every logged exception reaches self-repair
            if get_settings().background_loops:
                errwatch.start(stopping)
            async with running():
                yield
        stopping.set()

    @asynccontextmanager
    async def running() -> AsyncIterator[None]:
        try:
            with session_scope() as s:
                seed_agents(s)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("seeding agents failed (did migrations run?)")
        try:
            with session_scope() as s:
                delivery.seed_lessons(s)   # ADR-153
            with session_scope() as s:
                distill.seed(s)   # ADR-166: the platform's own mistakes of Dec 7, 2026
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("seeding the delivery lessons failed")
        try:
            with session_scope() as s:
                proof.write_agent_file(s)   # ADR-154: projects/.aiops-ci-agent.json for the local CI agent
            with session_scope() as s:
                upgrade.write_agent_file(s)   # ADR-186: projects/.aiops-upgrader.json for auto-upgrade.ps1
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("writing the CI agent file failed")
        try:
            with session_scope() as s:
                selfrepair.configure_platform_project(s)   # ADR-188: the platform works on itself via PRs
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("configuring the platform's own project failed")
        if get_settings().local_projects_root or get_settings().quick_projects_root:
            threading.Thread(target=_local_folders_loop, name="local-folders", daemon=True).start()
        from app.services.terminal_hub import hub

        try:
            await hub.start()   # ADR-201: live terminals; closes the ones a restart cut off
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("starting the terminal hub failed")
        from app.services.hf_relay import relays

        try:
            await relays.start()   # ADR-211: HF 中转 for the machines that have it on
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("starting the HF relays failed")
        from app.services import bookings, idle, video_vision

        loops = [asyncio.create_task(bookings.monitor_forever()),   # ADR-202: is the timetable kept
                 asyncio.create_task(release_check.forever(app)),   # ADR-253: after an update, read through it all
                 asyncio.create_task(idle.forever()),   # ADR-254: in use, or time to sleep
                 asyncio.create_task(cpuwatch.forever()),   # ADR-257: what ran when it used more than a core
                 asyncio.create_task(video_vision.forever())] if get_settings().background_loops else []
        # ADR-209: a video's picture, on the GPU machine. Off in tests (Settings.background_loops, lessons 10j)
        yield
        for loop in loops:
            loop.cancel()
        await relays.stop()
        await hub.stop()

    app = FastAPI(
        lifespan=lifespan, title="AI Ops Centre", version="0.1.0",
        openapi_url=f"{API}/openapi.json", docs_url=f"{API}/docs",
    )
    origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
    # Starlette runs the last-added middleware first: CORS, then rate limits, then idempotency.
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    app.add_middleware(cpuwatch.CountRequests)   # ADR-257, outermost: refused requests cost time too

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": exc.message, "code": exc.code})

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        """A bug of ours (ADR-253): counted for self-repair by the address as documented, without ids."""
        route = getattr(request.scope.get("route"), "path", "")
        errwatch.note("api", f"{request.method} {route}", exc)
        words = "平台内部出错了，已经自动记下来排查。"
        return JSONResponse(status_code=500, content={"detail": words, "code": "internal"})

    @app.get(f"{API}/health", tags=["system"])
    def health() -> dict:
        with session_scope() as s:
            s.execute(text("SELECT 1"))
        return {"status": "ok"}

    secured = [Depends(require_auth)]
    for router in (projects.router, tasks.router, conversations.router, brainstorm.router, agents.router, runs.router,
                   approvals.router, system.router, auth.router, incubator.router, learning.router, machines.router,
                   videos.router, desk.router, extension.manage):
        app.include_router(router, prefix=API, dependencies=secured)
    app.include_router(auth.public, prefix=API)  # login itself needs no token
    app.include_router(ci.router, prefix=API)    # the local CI agent: its own token (ADR-154)
    app.include_router(upgrader.router, prefix=API)   # the PC's automatic upgrade program (ADR-186)
    # ADR-201: joining machines and the machine agent (their own one-time codes / tokens)
    app.include_router(machines.public, prefix=API)
    app.include_router(videos.public, prefix=API)   # ADR-209: one-off frame downloads for the vision machine
    app.include_router(extension.public, prefix=API)   # ADR-231: the browser extension, with its own token
    app.include_router(machines.short, prefix="/api")   # /api/m/<code>: the short setup address
    app.include_router(ws.router, prefix=API)
    app.include_router(machines.ws_router, prefix=API)
    app.include_router(machines.share_router, prefix=API)   # ADR-202: a share link's timetable (its token)

    return app


app = create_app()
