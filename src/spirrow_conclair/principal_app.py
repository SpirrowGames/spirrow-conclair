"""UDS principal app: the only surface that records ``authenticated_principal``.

T-conclair-relay-principal-surface v1 §2 (msg-027). A separate FastAPI app,
run as a separate process (``spirrow-conclair-principal``) on a Unix domain
socket. It carries four write routes -- open / post / close / relay -- on the
same paths as the TCP app, plus ``POST /v1/agent_sessions/{uuid}/operator_end``
(T-conclair-session-operator-end-without-claim-token, which exists on this
app only), and no read route and no web UI.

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

Peer uid (T-conclair-session-operator-end-without-claim-token v3 Obj-2-1,
msg-174, ruling A msg-170): with ``Settings.principal_peer_uid`` set, every
accepted connection's ``SO_PEERCRED`` uid is compared with it and a
different uid -- or a peer whose credentials cannot be read -- is closed in
``connection_made``, before any byte of HTTP is parsed
(``tests/unit/test_principal_socket.py::test_other_peer_uid_is_closed_before_http``).
Unset, no peer is checked (v4 Obj-3-4) and operator_end refuses every call.
The socket that is checked at startup is the object uvicorn listens on: it
is passed through ``Server.run(sockets=[...])``, not re-opened from an fd.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import stat
import struct
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, FastAPI, Request, status
from fastapi import Path as PathParam

from spirrow_conclair import __version__
from spirrow_conclair import db as _db
from spirrow_conclair.api import messages as messages_api
from spirrow_conclair.api import threads as threads_api
from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.api.relay import router as relay_router
from spirrow_conclair.api.relay_open import router as relay_open_router
from spirrow_conclair.api.relay_open_decide import router as relay_open_decide_router
from spirrow_conclair.config import Settings, get_settings
from spirrow_conclair.db import SessionDep, dispose_db, init_db
from spirrow_conclair.exceptions import (
    ChatroomOperatorEndPermissionError,
    ChatroomRelayPermissionError,
)
from spirrow_conclair.schemas import (
    CloseThreadResponse,
    OpenThreadResponse,
    PostMessageResponse,
)
from spirrow_conclair.schemas.agent_session import BoardState
from spirrow_conclair.schemas.operator_end import OperatorEndRequest, OperatorEndResponse
from spirrow_conclair.schemas.uds import (
    UdsCloseThreadRequest,
    UdsOpenThreadRequest,
    UdsPostMessageRequest,
)
from spirrow_conclair.services.agent_session import derive_board_state
from spirrow_conclair.services.identity import note_identity
from spirrow_conclair.services.operator_end import authorize_principal, operator_end
from spirrow_conclair.services.operator_end_approval import (
    ApprovalVerdict,
    resolve_effective_grants,
)

logger = logging.getLogger(__name__)

ProjectPath = Annotated[str, PathParam(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, PathParam(min_length=1, max_length=200)]
SessionUuidPath = Annotated[str, PathParam(min_length=1, max_length=200)]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Same as ``main.lifespan``; not imported from there because importing
    # ``spirrow_conclair.main`` builds the whole TCP app at import time.
    init_db(app.state.settings)
    try:
        await apply_operator_end_approval(app)
        # Set on every successful startup, right before serving: the
        # construction time would count time this app did not serve (PR #50
        # gate round 1, finding 2).
        app.state.started_monotonic = time.monotonic()
        yield
    finally:
        await dispose_db()


async def apply_operator_end_approval(app: FastAPI) -> ApprovalVerdict:
    """Match the grants this app loaded against the approval record and store
    the result as ``app.state.operator_end_effective_grants`` -- the only
    grants operator_end authorises against (v2.3 Obj-4-3). Logs one line with
    no principal and no host. Pinned by
    tests/integration/test_api_operator_end.py::test_mismatched_approval_refuses_the_call;
    a raising lookup leaves the grants empty, pinned by
    tests/unit/test_operator_end_quiescence.py::test_failed_lookup_disables_and_starts."""
    try:
        async with _db.get_sessionmaker()() as session:
            verdict = await resolve_effective_grants(session, app.state.settings)
    except Exception:  # noqa: BLE001 - fail closed, keep the write routes up
        # A failed read disables operator_end; it does not stop the app (PR
        # #50 gate round 1, finding 3). No exception text: it could carry a
        # stored value.
        verdict = ApprovalVerdict(False, "lookup_failed")
    app.state.operator_end_effective_grants = verdict.effective_grants
    logger.info(verdict.log_line())
    return verdict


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


#: Key of the ASGI ``scope["state"]`` entry the peer-checked listener writes
#: for a connection whose ``SO_PEERCRED`` uid it verified. Only
#: ``peer_checked_protocol`` writes it; a client cannot (scope state is
#: server-side), and this app's lifespan yields no state of its own.
PEER_VERIFIED_STATE_KEY = "spirrow_conclair.principal_peer_uid_verified"


def require_checked_listener(request: Request, settings: Settings) -> None:
    """operator_end runs only behind the listener ``main`` builds.

    Two pieces of server-generated state, both required:

    - ``app.state.operator_end_startup_checked`` -- set by ``main`` only after
      ``prepare_principal_listener`` ran ``check_operator_end_startup`` on the
      socket it serves;
    - ``scope["state"][PEER_VERIFIED_STATE_KEY]`` -- set per connection by
      ``peer_checked_protocol`` to the verified peer uid, which must equal
      ``principal_peer_uid``.

    The same app served any other way (another ASGI server, a test
    transport) gets 403 ``peer_unverified`` / ``startup_unchecked``:
    tests/integration/test_api_operator_end.py::test_exported_factory_without_checked_listener_is_refused.
    """
    if not getattr(request.app.state, "operator_end_startup_checked", False):
        raise ChatroomOperatorEndPermissionError(
            "startup_unchecked", "operator_end is served only by the checked principal listener"
        )
    verified = request.scope.get("state", {}).get(PEER_VERIFIED_STATE_KEY)
    if verified is None or verified != settings.principal_peer_uid:
        raise ChatroomOperatorEndPermissionError(
            "peer_unverified", "this connection's peer uid was not verified by the listener"
        )


sessions = APIRouter(prefix="/v1/agent_sessions", tags=["principal"])


@sessions.post(
    "/{cc_session_uuid}/operator_end",
    response_model=OperatorEndResponse,
    summary="Close a loop session row without its claim token (operator, audited)",
)
async def uds_operator_end(
    request: Request,
    cc_session_uuid: SessionUuidPath,
    body: OperatorEndRequest,
    session: SessionDep,
) -> OperatorEndResponse:
    """``services.operator_end`` holds the rules and their order. The relay
    principal is refused first, as on every non-relay UDS route."""
    _refuse_relay_principal(request, body.authenticated_principal)
    settings = request.app.state.settings
    hosts = authorize_principal(
        settings, request.app.state.operator_end_effective_grants, body.authenticated_principal
    )
    require_checked_listener(request, settings)
    started = request.app.state.started_monotonic
    uptime = 0.0 if started is None else time.monotonic() - started
    async with session.begin():
        result, row, audit_id = await operator_end(
            session, cc_session_uuid, body, hosts, server_uptime_s=uptime
        )
        response = OperatorEndResponse(
            result=result,  # type: ignore[arg-type,unused-ignore]
            cc_session_uuid=row.cc_session_uuid,
            audit_id=audit_id,
            board_state=BoardState(**derive_board_state(row)),
        )
    return response


def create_principal_app(settings: Settings | None = None) -> FastAPI:
    """The UDS app: four write routes, operator_end, error handlers, nothing else.

    ``tests/unit/test_principal_app_routes.py`` pins the route set of this
    app and that the TCP app (``main.create_app``) has neither the relay
    route nor operator_end.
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
    # Empty until the lifespan has matched the approval record: an app that
    # never ran it authorises nothing (fail-closed).
    app.state.operator_end_effective_grants = {}
    # ``None`` until the lifespan has started: step 7c refuses (fail-closed).
    app.state.started_monotonic = None
    register_error_handlers(app)
    app.include_router(writes)
    app.include_router(relay_router)
    app.include_router(relay_open_router)
    app.include_router(relay_open_decide_router)
    app.include_router(sessions)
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


# --- peer uid ----------------------------------------------------------------

#: ``struct ucred`` of Linux ``SO_PEERCRED``: ``pid_t`` (signed), then
#: ``uid_t`` and ``gid_t`` (unsigned 32-bit). ``"3i"`` would read uid
#: 2147483648 as negative: tests/unit/test_operator_end.py::test_ucred_uid_is_unsigned.
_UCRED = struct.Struct("iII")


def decode_ucred_uid(raw: bytes) -> int:
    """The uid of a raw ``struct ucred``; raises ``struct.error`` on a bad size."""
    _pid, uid, _gid = _UCRED.unpack(raw)
    return int(uid)


def peer_uid(sock: socket.socket) -> int | None:
    """The connected peer's uid from ``SO_PEERCRED``, or ``None`` when the
    platform has no ``SO_PEERCRED`` or the read fails (the caller refuses)."""
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return None
    try:
        return decode_ucred_uid(sock.getsockopt(socket.SOL_SOCKET, opt, _UCRED.size))
    except (OSError, struct.error):
        return None


def peer_checked_protocol(base: type[asyncio.Protocol], allowed_uid: int) -> type[asyncio.Protocol]:
    """``base`` (uvicorn's HTTP protocol) with a peer uid gate in
    ``connection_made``: a connection whose peer is not ``allowed_uid``
    is closed before ``data_received`` can run, so no request is parsed."""

    class PeerCheckedProtocol(base):  # type: ignore[valid-type, misc]
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            super().connection_made(transport)
            sock = transport.get_extra_info("socket")
            uid = peer_uid(sock) if sock is not None else None
            if uid != allowed_uid:
                logger.warning("principal socket: peer uid %s refused", uid)
                transport.close()
                return
            # Per connection: uvicorn copies ``app_state`` into every
            # request's ``scope["state"]``; rebinding it on this instance
            # marks this connection's requests only.
            self.app_state = {**self.app_state, PEER_VERIFIED_STATE_KEY: uid}  # type: ignore[has-type]

    PeerCheckedProtocol.__name__ = f"PeerChecked{base.__name__}"
    return PeerCheckedProtocol


def http_protocol_for(settings: Settings) -> type[asyncio.Protocol] | str:
    """uvicorn's ``http`` setting: ``auto`` unchanged while no peer uid is
    configured (v4 Obj-3-4), else the peer-checked subclass of the same
    protocol ``auto`` picks."""
    if settings.principal_peer_uid is None:
        return "auto"
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    return peer_checked_protocol(AutoHTTPProtocol, settings.principal_peer_uid)


# --- operator_end startup check ---------------------------------------------


def check_operator_end_startup(
    settings: Settings,
    *,
    self_uid: int,
    sgadmin_uid: int | None,
    socket_stat: os.stat_result,
) -> None:
    """With non-empty ``operator_end_grants``, refuse to start unless
    (v3 Obj-2-1 §3 as narrowed by v5 Obj-4-2, msg-178):

    - ``principal_peer_uid`` is set,
    - it is not 0, the ``sgadmin`` uid, or this process's uid,
    - the bound socket's owner (``socket_stat``, a stat of the socket the
      server will listen on) is neither ``sgadmin`` nor root.

    That is all it guarantees: the current sgadmin-owned layout, and the
    forbidden uids, cannot enable operator_end. Whether the migration is
    complete (where code / venv / config live and who can write them) is
    checked at deploy time, not here. Empty grants check nothing.
    Pinned by tests/unit/test_operator_end_startup.py.
    """
    if not settings.operator_end_grants:
        return
    peer = settings.principal_peer_uid
    if peer is None:
        raise PrincipalSocketError(
            "operator_end_grants is set but principal_peer_uid is not; refusing to start"
        )
    forbidden = {0, self_uid} | ({sgadmin_uid} if sgadmin_uid is not None else set())
    if peer in forbidden:
        raise PrincipalSocketError(
            "principal_peer_uid is root, sgadmin or this process; refusing to start"
        )
    owner = socket_stat.st_uid
    if owner == 0 or (sgadmin_uid is not None and owner == sgadmin_uid):
        raise PrincipalSocketError(
            "operator_end_grants is set but the socket is owned by root or sgadmin; "
            "refusing to start"
        )


#: The shared account whose processes must not reach operator_end (ruling A).
SGADMIN_USER = "sgadmin"


def _uid_of(user: str) -> int | None:
    try:
        import pwd
    except ImportError:  # not POSIX
        return None
    try:
        uid: int = pwd.getpwnam(user).pw_uid  # type: ignore[attr-defined,unused-ignore]
        return uid
    except KeyError:
        return None


def prepare_principal_listener(
    settings: Settings,
    *,
    self_uid: int,
    sgadmin_uid: int | None,
) -> socket.socket:
    """Bind the socket and run the operator_end startup check on *that*
    socket: the stat is of the name the bound object reports
    (``getsockname()``), the filesystem node clients connect through. An
    ``fstat`` of the fd would describe the sockfs inode instead. The
    returned object is the one ``main`` hands to uvicorn."""
    if not settings.principal_socket_path:
        raise SystemExit("PRINCIPAL_SOCKET_PATH is not set; refusing to start")
    sock = bind_principal_socket(Path(settings.principal_socket_path))
    try:
        check_operator_end_startup(
            settings,
            self_uid=self_uid,
            sgadmin_uid=sgadmin_uid,
            socket_stat=os.stat(sock.getsockname()),
        )
    except BaseException:
        sock.close()
        raise
    return sock


def main() -> None:
    import uvicorn

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    sock = prepare_principal_listener(
        settings,
        self_uid=os.getuid(),  # type: ignore[attr-defined,unused-ignore]
        sgadmin_uid=_uid_of(SGADMIN_USER),
    )
    app = create_principal_app(settings)
    # ``prepare_principal_listener`` has just run ``check_operator_end_startup``
    # on ``sock``; only now may operator_end serve (``require_checked_listener``).
    app.state.operator_end_startup_checked = True
    config = uvicorn.Config(
        app,
        http=http_protocol_for(settings),
        log_level=settings.log_level.lower(),
        access_log=False,
    )
    uvicorn.Server(config).run(sockets=[sock])


__all__ = [
    "create_principal_app",
    "bind_principal_socket",
    "check_operator_end_startup",
    "decode_ucred_uid",
    "require_checked_listener",
    "PEER_VERIFIED_STATE_KEY",
    "http_protocol_for",
    "peer_checked_protocol",
    "peer_uid",
    "prepare_principal_listener",
    "check_socket_dir",
    "check_socket_mode",
    "main",
    "PrincipalSocketError",
]
