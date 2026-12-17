"""Principal socket: the operator_end startup check and the per-connection peer uid.

T-conclair-session-operator-end-without-claim-token v3 Obj-2-1 / Obj-2-2
(msg-174), v4 Obj-3-2..3-4 (msg-176), v5 Obj-4-2 (msg-178); ruling A
(msg-170). Real sockets, real ``SO_PEERCRED`` -- no mock of either.

What CI can and cannot show (v4 Obj-3-3): a test client runs as the same
uid as the server, and non-empty grants refuse that uid at startup. So the
same-uid positive case here is the *grants-empty* one; the grants-enabled
path is covered by the startup-check tests plus the HTTP-layer tests of
``tests/integration/test_api_operator_end.py``, and the deploy runs the
real-uid probe (v5 Obj-4-1).
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from spirrow_conclair import principal_app
from spirrow_conclair.config import Settings
from spirrow_conclair.principal_app import (
    PEER_VERIFIED_STATE_KEY,
    PrincipalSocketError,
    check_operator_end_startup,
    create_principal_app,
    http_protocol_for,
    prepare_principal_listener,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="AF_UNIX sockets and uids are POSIX-only"
)

DB = "postgresql+asyncpg://u:p@127.0.0.1:1/x"
OPERATOR = "google:operator@example.com"
GRANTS = {OPERATOR: ["host-a"]}
needs_peercred = pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED is Linux-only"
)


def _settings(path: Path | None = None, **over: Any) -> Settings:
    return Settings(database_url=DB, principal_socket_path=str(path) if path else "", **over)


@pytest.fixture
def sock_dir(tmp_path: Path) -> Path:
    # Short path: AF_UNIX paths are limited to ~108 bytes.
    d = tmp_path / "s"
    d.mkdir(mode=0o750)
    os.chmod(d, 0o750)
    return d


def _uid() -> int:
    return os.getuid()


def _other(n: int = 1) -> int:
    """A uid that is not ours and not root."""
    return _uid() + 1000 + n


# --- the startup check, value by value -----------------------------------------


def test_empty_grants_check_nothing(sock_dir: Path) -> None:
    """Grants empty: today's startup, whatever the peer uid and owner."""
    st = os.stat(sock_dir)
    for peer in (None, 0, _uid()):
        check_operator_end_startup(
            _settings(principal_peer_uid=peer), self_uid=_uid(), sgadmin_uid=_uid(), socket_stat=st
        )


def test_grants_without_peer_uid_refuse(sock_dir: Path) -> None:
    with pytest.raises(PrincipalSocketError, match="principal_peer_uid is not"):
        check_operator_end_startup(
            _settings(operator_end_grants=GRANTS),
            self_uid=_other(1),
            sgadmin_uid=_other(2),
            socket_stat=os.stat(sock_dir),
        )


@pytest.mark.parametrize("which", ["root", "sgadmin", "self"])
def test_grants_refuse_a_forbidden_peer_uid(sock_dir: Path, which: str) -> None:
    self_uid, sgadmin_uid = _other(1), _other(2)
    peer = {"root": 0, "sgadmin": sgadmin_uid, "self": self_uid}[which]
    with pytest.raises(PrincipalSocketError, match="root, sgadmin or this process"):
        check_operator_end_startup(
            _settings(operator_end_grants=GRANTS, principal_peer_uid=peer),
            self_uid=self_uid,
            sgadmin_uid=sgadmin_uid,
            socket_stat=os.stat(sock_dir),
        )


# --- the startup check on the real bound socket ---------------------------------


def test_bound_socket_owned_by_sgadmin_refuses_and_is_closed(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real socket's owner is our uid; injecting it as ``sgadmin`` makes
    the owner check fire on the socket the server would listen on."""
    closed: list[socket.socket] = []
    real_bind = principal_app.bind_principal_socket

    def spy_bind(path: Path) -> socket.socket:
        sock = real_bind(path)
        closed.append(sock)
        return sock

    monkeypatch.setattr(principal_app, "bind_principal_socket", spy_bind)
    path = sock_dir / "p.sock"
    s = _settings(path, operator_end_grants=GRANTS, principal_peer_uid=_other(3))
    with pytest.raises(PrincipalSocketError, match="owned by root or sgadmin"):
        prepare_principal_listener(s, self_uid=_other(1), sgadmin_uid=_uid())
    assert len(closed) == 1 and closed[0].fileno() == -1


@pytest.mark.skipif(os.name == "posix" and os.getuid() == 0, reason="owner would be root")
def test_allowed_configuration_returns_the_checked_listening_socket(sock_dir: Path) -> None:
    path = sock_dir / "p.sock"
    s = _settings(path, operator_end_grants=GRANTS, principal_peer_uid=_other(3))
    sock = prepare_principal_listener(s, self_uid=_other(1), sgadmin_uid=_other(2))
    try:
        assert sock.getsockname() == str(path)
        assert os.stat(path).st_uid == _uid()
        sock.listen()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(str(path))
        client.close()
    finally:
        sock.close()


def test_main_serves_the_very_socket_it_checked(
    sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``main`` hands uvicorn the checked object itself (``sockets=[...]``),
    not a socket re-opened from an fd."""
    import uvicorn

    path = sock_dir / "p.sock"
    monkeypatch.setattr(principal_app, "get_settings", lambda: _settings(path))
    prepared: list[socket.socket] = []
    real_prepare = principal_app.prepare_principal_listener

    def spy_prepare(*a: Any, **kw: Any) -> socket.socket:
        sock = real_prepare(*a, **kw)
        prepared.append(sock)
        return sock

    served: list[Any] = []

    def fake_run(self: Any, sockets: list[socket.socket] | None = None) -> None:
        served.append((self.config, sockets))

    monkeypatch.setattr(principal_app, "prepare_principal_listener", spy_prepare)
    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    principal_app.main()
    try:
        config, sockets = served[0]
        assert sockets is not None and len(sockets) == 1
        assert sockets[0] is prepared[0]
        assert config.fd is None and config.uds is None
        # Set only after the startup check ran on that socket (gate round 1 item 1).
        assert config.app.state.operator_end_startup_checked is True
    finally:
        prepared[0].close()


# --- the per-connection peer uid --------------------------------------------------


@pytest.fixture
def serve(sock_dir: Path) -> Iterator[Any]:
    """Start the principal app on a real socket in a thread; yield a starter."""
    import uvicorn

    servers: list[tuple[Any, threading.Thread]] = []

    def start(settings: Settings, app: Any = None) -> Path:
        path = Path(settings.principal_socket_path)
        sock = prepare_principal_listener(settings, self_uid=_other(1), sgadmin_uid=_other(2))
        config = uvicorn.Config(
            app if app is not None else create_principal_app(settings),
            http=http_protocol_for(settings),
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        t.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.02)
        servers.append((server, t))
        return path

    yield start
    for server, t in servers:
        server.should_exit = True
        t.join(timeout=10)


def _request(path: Path, method: str, target: str, body: str = "{}") -> bytes:
    raw = (
        f"{method} {target} HTTP/1.1\r\nHost: principal\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n{body}"
    ).encode()
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(10)
    c.connect(str(path))
    try:
        try:
            c.sendall(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass
        out = b""
        while True:
            try:
                chunk = c.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            out += chunk
        return out
    finally:
        c.close()


def _status(resp: bytes) -> int:
    assert resp.startswith(b"HTTP/1.1 "), resp[:80]
    return int(resp.split(b" ", 2)[1])


OPEN = "/v1/projects/p/threads"
POST = "/v1/projects/p/threads/T-1/messages"
CLOSE = "/v1/projects/p/threads/T-1/close"
RELAY = "/v1/projects/p/threads/T-1/relay"
OP_END = "/v1/agent_sessions/0f0e0d0c-0000-4000-8000-000000000001/operator_end"
OP_BODY = (
    '{"authenticated_principal": "google:operator@example.com", '
    '"claimed_os_user": "sgadmin", "ruling": "p/msg-1", "evidence": {}}'
)


def test_unset_peer_uid_keeps_the_four_routes_reachable_and_refuses_operator_end(
    serve: Any, sock_dir: Path
) -> None:
    """v4 Obj-3-4: no peer check while unset. An empty body reaches each of
    the four routes (their 422, not an unrouted 404); operator_end is 403."""
    path = serve(_settings(sock_dir / "p.sock"))
    for target in (OPEN, POST, CLOSE, RELAY):
        resp = _request(path, "POST", target)
        assert _status(resp) == 422, (target, resp[:200])
    resp = _request(path, "POST", OP_END, OP_BODY)
    assert _status(resp) == 403
    assert b'"OperatorEndNotAllowed"' in resp and b'"peer_uid_unset"' in resp


@needs_peercred
def test_matching_peer_uid_reaches_http(serve: Any, sock_dir: Path) -> None:
    """Same uid, grants empty (the only same-uid positive case, v4 Obj-3-3)."""
    path = serve(_settings(sock_dir / "p.sock", principal_peer_uid=_uid()))
    assert _status(_request(path, "POST", OPEN)) == 422
    resp = _request(path, "POST", OP_END, OP_BODY)
    assert _status(resp) == 403 and b'"grants_empty"' in resp


@needs_peercred
@pytest.mark.parametrize("target", [OP_END, OPEN, POST, CLOSE, RELAY])
def test_other_peer_uid_is_closed_before_http(serve: Any, sock_dir: Path, target: str) -> None:
    """A peer uid that is not the configured one gets no HTTP response at
    all, on operator_end and on the existing routes alike."""
    path = serve(_settings(sock_dir / "p.sock", principal_peer_uid=_other(5)))
    resp = _request(path, "POST", target, OP_BODY)
    assert resp == b""


def _probe_app(settings: Settings) -> Any:
    """The principal app plus one route that echoes the verified-peer mark."""
    from fastapi import Request

    app = create_principal_app(settings)

    async def probe(request: Request) -> dict[str, Any]:
        return {"verified": request.scope.get("state", {}).get(PEER_VERIFIED_STATE_KEY)}

    app.add_api_route("/probe", probe, methods=["GET"])
    return app


@needs_peercred
def test_listener_marks_a_verified_connection(serve: Any, sock_dir: Path) -> None:
    """The peer-checked protocol puts the verified uid into the request's
    ``scope["state"]`` -- the mark ``require_checked_listener`` demands."""
    s = _settings(sock_dir / "p.sock", principal_peer_uid=_uid())
    path = serve(s, _probe_app(s))
    resp = _request(path, "GET", "/probe", "")
    assert _status(resp) == 200
    assert resp.endswith(b'{"verified":' + str(_uid()).encode() + b"}")


def test_unchecked_listener_marks_nothing(serve: Any, sock_dir: Path) -> None:
    """No peer uid configured: no protocol gate, so no mark is written."""
    s = _settings(sock_dir / "p.sock")
    path = serve(s, _probe_app(s))
    resp = _request(path, "GET", "/probe", "")
    assert _status(resp) == 200 and resp.endswith(b'{"verified":null}')
