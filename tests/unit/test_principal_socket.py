"""Principal socket: bound 0660, refuses an other-writable directory."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from spirrow_conclair.principal_app import (
    PrincipalSocketError,
    bind_principal_socket,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="AF_UNIX permissions are POSIX-only"
)


@pytest.fixture
def sock_dir(tmp_path: Path) -> Path:
    # Short path: AF_UNIX paths are limited to ~108 bytes.
    d = tmp_path / "s"
    d.mkdir(mode=0o750)
    os.chmod(d, 0o750)
    return d


def test_socket_is_created_0660(sock_dir: Path) -> None:
    path = sock_dir / "p.sock"
    sock = bind_principal_socket(path)
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o660
        assert path.is_socket()
    finally:
        sock.close()


def test_other_writable_directory_refuses_to_start(sock_dir: Path) -> None:
    os.chmod(sock_dir, 0o777)
    with pytest.raises(PrincipalSocketError, match="writable by other"):
        bind_principal_socket(sock_dir / "p.sock")
    assert not (sock_dir / "p.sock").exists()


def test_existing_path_refuses_to_start(sock_dir: Path) -> None:
    path = sock_dir / "p.sock"
    path.write_text("")
    with pytest.raises(PrincipalSocketError, match="already exists"):
        bind_principal_socket(path)
