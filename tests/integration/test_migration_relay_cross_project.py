"""Migration 0021 pre-flight: X-2 (no '/' in thread ids) and Obj-2-1.

Same throw-away-database approach as ``test_migration_relay_open_decisions``.
Obj-2-1: the "relay post without project" check must not fire on ordinary
rows (``relay_origin`` SQL NULL) nor on relay-open decision rows, which carry
``origin_project`` instead of ``project``; it must fire on a relay post that
lacks ``project``.

Sync test on purpose -- alembic's env.py calls ``asyncio.run()`` internally.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command

SCRATCH_DB = "conclair_migtest_relay_cross_project"


async def _exec(url: str, statement: str, *, autocommit: bool = False) -> None:
    kwargs = {"isolation_level": "AUTOCOMMIT"} if autocommit else {}
    engine = create_async_engine(url, **kwargs)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


def _run(url: str, statement: str) -> None:
    asyncio.run(_exec(url, statement))


def _thread(url: str, thread_id: str, msg_id: str) -> None:
    _run(
        url,
        "INSERT INTO threads (project, thread_id, title, owner, status, created_at, "
        f"created_by_msg) VALUES ('p', '{thread_id}', 't', 'Bohr', 'active', now(), "
        f"'{msg_id}')",
    )
    _msg(url, thread_id, msg_id, origin=None)


def _msg(url: str, thread_id: str, msg_id: str, *, origin: str | None) -> None:
    ro = "NULL" if origin is None else f"'{origin}'::jsonb"
    principal = "NULL" if origin is None else "'tailnet:test'"
    _run(
        url,
        "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, type, "
        "content, relay_origin, authenticated_principal) VALUES "
        f"('p', '{msg_id}', '{thread_id}', 'Bohr', now(), 'report', 'x', {ro}, {principal})",
    )


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    target = database_url.rsplit("/", 1)[0] + f"/{SCRATCH_DB}"
    drop = f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"'
    asyncio.run(_exec(database_url, drop, autocommit=True))
    asyncio.run(_exec(database_url, f'CREATE DATABASE "{SCRATCH_DB}"', autocommit=True))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = target
    try:
        yield target
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        asyncio.run(_exec(database_url, drop, autocommit=True))


def _cfg(url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_0021_passes_with_ordinary_and_decision_rows(scratch_url: str) -> None:
    cfg = _cfg(scratch_url)
    command.upgrade(cfg, "0020")
    _thread(scratch_url, "T-plain", "msg-001")
    _msg(scratch_url, "T-plain", "msg-002", origin=None)
    _msg(
        scratch_url,
        "T-plain",
        "msg-003",
        origin='{"kind": "approved-open", "origin_project": "p", "origin_thread": "T-x"}',
    )
    _msg(
        scratch_url,
        "T-plain",
        "msg-004",
        origin='{"kind": "post", "project": "p", "thread_id": "T-x", "head_msg_id": "msg-1"}',
    )
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0020")
    command.upgrade(cfg, "head")


def test_0021_aborts_on_relay_post_without_project(scratch_url: str) -> None:
    cfg = _cfg(scratch_url)
    command.upgrade(cfg, "0020")
    _thread(scratch_url, "T-plain", "msg-001")
    _msg(
        scratch_url,
        "T-plain",
        "msg-002",
        origin='{"kind": "post", "thread_id": "T-x", "head_msg_id": "msg-1"}',
    )
    with pytest.raises(RuntimeError) as exc:
        command.upgrade(cfg, "head")
    assert "p/msg-002" in str(exc.value)
    assert "msg-001" not in str(exc.value)


def test_0021_aborts_on_thread_id_with_slash(scratch_url: str) -> None:
    cfg = _cfg(scratch_url)
    command.upgrade(cfg, "0020")
    _thread(scratch_url, "T-ok", "msg-001")
    _thread(scratch_url, "a/T-bad", "msg-002")
    with pytest.raises(RuntimeError) as exc:
        command.upgrade(cfg, "head")
    assert "p/a/T-bad" in str(exc.value)
    assert "T-ok" not in str(exc.value)
