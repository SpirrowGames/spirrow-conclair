"""Migration 0019 pre-flight across upgrade -> use -> downgrade -> upgrade.

Same throw-away-database approach as ``test_migration_summon``. A thread the
relay opened itself (msg-001 carries server-written ``relay_origin`` of an
open kind) keeps the reserved tag through a downgrade and must not block the
re-upgrade; a thread that carries the tag without that provenance still does.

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

SCRATCH_DB = "conclair_migtest_relay_open"


async def _exec(url: str, statement: str, *, autocommit: bool = False) -> None:
    kwargs = {"isolation_level": "AUTOCOMMIT"} if autocommit else {}
    engine = create_async_engine(url, **kwargs)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


def _thread(url: str, thread_id: str, *, msg_id: str, kind: str | None) -> None:
    """One tagged thread with one msg; ``(project, msg_id)`` is the msg key."""
    asyncio.run(
        _exec(
            url,
            "INSERT INTO threads (project, thread_id, title, owner, status, created_at, "
            f"created_by_msg, tags) VALUES ('p', '{thread_id}', 't', 'Bohr', 'active', now(), "
            """'msg-001', '["relay-opened"]')""",
        )
    )
    origin = "NULL" if kind is None else f"""'{{"kind": "{kind}"}}'"""
    principal = "NULL" if kind is None else "'relay:test'"
    asyncio.run(
        _exec(
            url,
            "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, type, "
            "content, relay_origin, authenticated_principal) VALUES "
            f"('p', '{msg_id}', '{thread_id}', 'Bohr', now(), 'propose', 'x', "
            f"{origin}, {principal})",
        )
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


def test_0019_upgrade_use_downgrade_upgrade(scratch_url: str) -> None:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    command.upgrade(cfg, "head")
    _thread(scratch_url, "T-relay", msg_id="msg-001", kind="open")
    command.downgrade(cfg, "0018")
    command.upgrade(cfg, "head")  # legitimate relay-opened thread: no abort

    command.downgrade(cfg, "0018")
    _thread(scratch_url, "T-forged", msg_id="msg-002", kind=None)
    with pytest.raises(RuntimeError, match="p/T-forged"):
        command.upgrade(cfg, "head")
