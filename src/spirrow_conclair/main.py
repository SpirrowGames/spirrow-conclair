"""FastAPI application entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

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

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    init_db(settings)
    heartbeat: asyncio.Task[None] | None = None
    try:
        await _record_declaration_listener_start()
        heartbeat = asyncio.create_task(_declaration_listener_heartbeat())
        yield
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        await dispose_db()


async def _record_declaration_listener_start() -> None:
    """Open this startup's availability window for step 7c of operator_end
    (0018). A failure stops the startup (``services.listener_start``)."""
    async with get_sessionmaker()() as session:
        await record_listener_start(session, DECLARATION_LISTENER)
        await session.commit()


async def _declaration_listener_heartbeat() -> None:
    """Report availability every ``HEARTBEAT_INTERVAL_S`` while serving. A
    failed beat is logged and retried; missed beats make step 7c refuse and,
    past ``AVAILABILITY_GAP_S``, start a new window (fail-closed)."""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_S)
        try:
            async with get_sessionmaker()() as session:
                await record_listener_heartbeat(session, DECLARATION_LISTENER)
                await session.commit()
        except Exception:  # noqa: BLE001 - keep beating; the gap is the signal
            logger.warning("declaration listener heartbeat failed")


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

    register_error_handlers(app)
    app.include_router(threads_router)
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
