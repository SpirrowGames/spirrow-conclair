"""UDS principal app: the only surface that records ``authenticated_principal``.

T-conclair-relay-principal-surface v1 §2 (msg-027). A separate FastAPI app,
run as a separate process (``spirrow-conclair-principal``) on a Unix domain
socket. It carries exactly four write routes -- open / post / close / relay
-- on the same paths as the TCP app, and no read route and no web UI.

- Every route requires a well-formed ``authenticated_principal``
  (``schemas.uds.check_principal``, 422 ``PrincipalInvalid``) and refuses a
  client-sent ``relay_origin`` (422 ``PrincipalFieldForbidden``).
- The relay principal (``Settings.relay_principal``) is refused on open /
  post / close (403 ``RelayPrincipalScope``): otherwise the relay credential
  could write the very ``references_threads`` that M-3 d counts as
  permission to relay.

Startup (``main``) binds the socket itself instead of using uvicorn's
``--uds``: uvicorn 0.46 ``Config.bind_socket`` chmods a UDS to 0o666
(``uvicorn/config.py:516-517``, read 2026-12-09). The socket is created
under ``umask(0o117)`` and chmodded to 0o660, then both the socket mode and
the parent directory are checked; any failure refuses to start
(``tests/unit/test_principal_socket.py``).
"""

from __future__ import annotations

import logging
import os
import socket
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, FastAPI, Request, status
from fastapi import Path as PathParam

from spirrow_conclair import __version__
from spirrow_conclair.api import messages as messages_api
from spirrow_conclair.api import threads as threads_api
from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.api.relay import router as relay_router
from spirrow_conclair.config import Settings, get_settings
from spirrow_conclair.db import SessionDep, dispose_db, init_db
from spirrow_conclair.exceptions import ChatroomRelayPermissionError
from spirrow_conclair.schemas import (
    CloseThreadResponse,
    OpenThreadResponse,
    PostMessageResponse,
)
from spirrow_conclair.schemas.uds import (
    UdsCloseThreadRequest,
    UdsOpenThreadRequest,
    UdsPostMessageRequest,
)
from spirrow_conclair.services.identity import note_identity

logger = logging.getLogger(__name__)

ProjectPath = Annotated[str, PathParam(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, PathParam(min_length=1, max_length=200)]

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Same as ``main.lifespan``; not imported from there because importing
    # ``spirrow_conclair.main`` builds the whole TCP app at import time.
    init_db(app.state.settings)
    try:
        yield
    finally:
        await dispose_db()


SOCKET_MODE = 0o660
SOCKET_UMASK = 0o117


def _refuse_relay_principal(request: Request, principal: str) -> None:
    relay_principal = request.app.state.settings.relay_principal
    if relay_principal and principal == relay_principal:
        raise ChatroomRelayPermissionError(
            "RelayPrincipalScope",
            "the relay principal may use the relay route only",
        )


writes = APIRouter(prefix="/v1/projects/{project}/threads", tags=["principal"])


@writes.post("", status_code=status.HTTP_201_CREATED, response_model=OpenThreadResponse)
async def uds_open_thread(
    request: Request, project: ProjectPath, body: UdsOpenThreadRequest, session: SessionDep
) -> OpenThreadResponse:
    _refuse_relay_principal(request, body.authenticated_principal)
    await note_identity(session, route="uds:open_thread", identity=body.owner)
    return await threads_api.open_thread_impl(
        project, body, session, authenticated_principal=body.authenticated_principal
    )


@writes.post(
    "/{thread_id}/messages",
    status_code=status.HTTP_201_CREATED,
    response_model=PostMessageResponse,
)
async def uds_post_message(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: UdsPostMessageRequest,
    session: SessionDep,
) -> PostMessageResponse:
    _refuse_relay_principal(request, body.authenticated_principal)
    await note_identity(session, route="uds:post_message", identity=body.author)
    return await messages_api.post_message_impl(
        project, thread_id, body, session, authenticated_principal=body.authenticated_principal
    )


@writes.post(
    "/{thread_id}/close",
    status_code=status.HTTP_201_CREATED,
    response_model=CloseThreadResponse,
)
async def uds_close_thread(
    request: Request,
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: UdsCloseThreadRequest,
    session: SessionDep,
) -> CloseThreadResponse:
    _refuse_relay_principal(request, body.authenticated_principal)
    await note_identity(session, route="uds:close_thread", identity=body.author)
    return await threads_api.close_thread_impl(
        project, thread_id, body, session, authenticated_principal=body.authenticated_principal
    )


def create_principal_app(settings: Settings | None = None) -> FastAPI:
    """The UDS app: four write routes, error handlers, nothing else.

    ``tests/unit/test_principal_app_routes.py`` pins the route set of this
    app and that the TCP app (``main.create_app``) has no relay route.
    """
    settings = settings or get_settings()
    app = FastAPI(
        title="spirrow-conclair-principal",
        version=__version__,
        lifespan=lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    register_error_handlers(app)
    app.include_router(writes)
    app.include_router(relay_router)
    return app


# --- startup ----------------------------------------------------------------


class PrincipalSocketError(RuntimeError):
    """The socket or its directory would let someone outside the group in."""


def check_socket_dir(path: Path) -> None:
    """Refuse a parent directory that other users can write to."""
    mode = path.stat().st_mode
    if mode & stat.S_IWOTH:
        raise PrincipalSocketError(
            f"{path} is writable by other ({stat.filemode(mode)}); refusing to start"
        )


def check_socket_mode(path: Path) -> None:
    """Refuse a socket with any ``other`` permission bit."""
    mode = path.stat().st_mode
    if mode & stat.S_IRWXO:
        raise PrincipalSocketError(
            f"{path} grants other access ({stat.filemode(mode)}); refusing to start"
        )


def bind_principal_socket(path: Path) -> socket.socket:
    """Bind ``path`` as a 0o660 UDS and verify it, or raise.

    The directory is checked before binding and the socket after, so a
    failure on either leaves no listening socket behind.
    """
    check_socket_dir(path.parent)
    # A leftover path is refused, not removed: systemd's RuntimeDirectory is
    # emptied on stop, so a path that exists here was not made by us.
    if path.exists() or path.is_symlink():
        raise PrincipalSocketError(f"{path} already exists; refusing to start")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
    old_umask = os.umask(SOCKET_UMASK)
    try:
        sock.bind(str(path))
    finally:
        os.umask(old_umask)
    try:
        os.chmod(path, SOCKET_MODE)
        check_socket_mode(path)
    except BaseException:
        sock.close()
        raise
    return sock


def main() -> None:
    import uvicorn

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    if not settings.principal_socket_path:
        raise SystemExit("PRINCIPAL_SOCKET_PATH is not set; refusing to start")
    sock = bind_principal_socket(Path(settings.principal_socket_path))
    config = uvicorn.Config(
        create_principal_app(settings),
        fd=sock.fileno(),
        log_level=settings.log_level.lower(),
        access_log=False,
    )
    uvicorn.Server(config).run()


__all__ = [
    "create_principal_app",
    "bind_principal_socket",
    "check_socket_dir",
    "check_socket_mode",
    "main",
    "PrincipalSocketError",
]
