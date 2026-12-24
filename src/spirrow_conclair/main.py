"""FastAPI application entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair import __version__
from spirrow_conclair.api import (
    agent_sessions_router,
    control_router,
    digest_router,
    events_router,
    identities_router,
    integrity_router,
    messages_router,
    projects_router,
    read_cursor_router,
    threads_router,
)
from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.api.relay_open_decide import read_router as open_requests_router
from spirrow_conclair.config import Settings, get_settings
from spirrow_conclair.db import dispose_db, get_sessionmaker, health_check, init_db
from spirrow_conclair.services.listener_start import (
    DECLARATION_LISTENER,
    HEARTBEAT_INTERVAL_S,
    record_listener_heartbeat,
    record_listener_start,
)
from spirrow_conclair.web import router as ui_router
from spirrow_conclair.web.deps import set_templates

logger = logging.getLogger(__name__)

#: This process's identity as the declaration listener's availability writer
#: (0018 ``writer_id``), generated once per process, at module import: two
#: lifespan startups in one process share it, and a forked child inherits
#: it. Each startup still opens a new window (``record_listener_start``);
#: the writer check only tells apart processes that imported separately.
LISTENER_WRITER_ID = str(uuid.uuid4())

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    init_db(settings)
    heartbeat: asyncio.Task[None] | None = None
    try:
        await _write_listener(record_listener_start)
        heartbeat = asyncio.create_task(_declaration_listener_heartbeat(app))
        app.state.listener_heartbeat = heartbeat
        yield
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        await dispose_db()


async def _write_listener(write: Callable[[AsyncSession, str, str], Awaitable[None]]) -> None:
    """One committed availability write (0018). At startup a failure stops
    the startup (``services.listener_start``)."""
    async with get_sessionmaker()() as session:
        await write(session, DECLARATION_LISTENER, LISTENER_WRITER_ID)
        await session.commit()


async def _declaration_listener_heartbeat(app: FastAPI) -> None:
    """Report availability every ``HEARTBEAT_INTERVAL_S`` while serving.

    The window is broken -- the next committed write opens a new one with
    ``record_listener_start`` -- after a failed beat or commit, or a failed
    declaration request (``app.state.declaration_failed``, set by the middleware in
    ``create_app``). Pinned by tests/unit/test_operator_end_quiescence.py::
    test_heartbeat_breaks_the_window_after_a_failure (PR #50 gate round 3).
    The DB gap check catches a late beat.
    """
    broken = False
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_S)
        # Order matters: a declaration failure already pending at this flag
        # read turns this beat into a start, so ``last_seen_at`` never
        # advances over such a failure without a new window in the same
        # write. A failure raised after the flag read, while this beat's
        # write is in flight, can still be followed by that one plain beat;
        # the two-observation confirmation (u1, u2) is what covers it. Step
        # 7c's confirmation relies on this (design v2.4 section 1);
        # pinned by tests/unit/test_operator_end_quiescence.py::
        # test_pending_failure_never_produces_a_plain_heartbeat.
        if app.state.declaration_failed:
            app.state.declaration_failed = False
            broken = True
        try:
            await _write_listener(record_listener_start if broken else record_listener_heartbeat)
        except Exception:  # noqa: BLE001 - keep beating; the window stays broken
            broken = True
            logger.warning("declaration listener heartbeat failed")
        else:
            broken = False


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper())

    app = FastAPI(
        title="spirrow-conclair",
        description="Chatroom persistence backend (FastAPI + PostgreSQL)",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.declaration_failed = False

    @app.middleware("http")
    async def _mark_declaration_failure(request: Request, call_next: Any) -> Any:
        # A declaration this listener could not accept breaks the
        # availability window (``_declaration_listener_heartbeat``).
        is_declaration = request.method == "PUT" and request.url.path.startswith(
            "/v1/agent_sessions/"
        )
        try:
            response = await call_next(request)
        except Exception:
            if is_declaration:
                app.state.declaration_failed = True
            raise
        if is_declaration and response.status_code >= 500:
            app.state.declaration_failed = True
        return response

    register_error_handlers(app)
    app.include_router(threads_router)
    app.include_router(open_requests_router)
    app.include_router(messages_router)
    app.include_router(events_router)
    app.include_router(integrity_router)
    app.include_router(read_cursor_router)
    app.include_router(projects_router)
    app.include_router(control_router)
    app.include_router(digest_router)
    app.include_router(agent_sessions_router)
    app.include_router(identities_router)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    set_templates(Jinja2Templates(directory=str(TEMPLATES_DIR)))
    app.include_router(ui_router)

    @app.get("/health")
    async def health() -> JSONResponse:
        db_ok = await health_check()
        if db_ok:
            return JSONResponse(
                {"status": "healthy", "db": "ok", "version": __version__},
                status_code=200,
            )
        return JSONResponse(
            {"status": "degraded", "db": "error", "version": __version__},
            status_code=503,
        )

    return app


app = create_app()


def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "spirrow_conclair.main:app",
        host="127.0.0.1",
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
