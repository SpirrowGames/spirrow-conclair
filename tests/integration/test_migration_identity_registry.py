"""Migration round-trip for 0015_identity_registry (T-identity-required-and-auto-read-cursor PR1).

Same throw-away-database approach as ``test_migration_agent_sessions``; the
scratch fixture is duplicated for the reason ``test_migration_disposition``
gives. The point that matters most: the upgrade itself inserts the meta
singleton ``(1, NULL, NULL, NULL)``, so the first ``PUT /v1/identities`` has a
row to lock (msg-065 Obj-2-2). The integration conftest re-inserts that row
between tests, so only a fresh database can show the migration did it.

Sync test on purpose: alembic's env.py calls ``asyncio.run()`` internally.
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

SCRATCH_DB = "conclair_migtest_identity_registry"
TABLES = ("chatroom_identities", "chatroom_identity_registry_meta", "identity_warnings")


async def _exec_autocommit(url: str, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


async def _rows(url: str, statement: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return [tuple(r) for r in (await conn.execute(text(statement))).all()]
    finally:
        await engine.dispose()


def _table_exists(url: str, table: str) -> bool:
    return bool(
        asyncio.run(
            _rows(url, f"SELECT 1 FROM information_schema.tables WHERE table_name = '{table}'")
        )
    )


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    target = database_url.rsplit("/", 1)[0] + f"/{SCRATCH_DB}"
    asyncio.run(_exec_autocommit(database_url, f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"'))
    asyncio.run(_exec_autocommit(database_url, f'CREATE DATABASE "{SCRATCH_DB}"'))
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = target
    try:
        yield target
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        asyncio.run(_exec_autocommit(database_url, f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"'))


def test_0015_upgrade_inserts_unsynced_singleton_and_round_trips(scratch_url: str) -> None:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    command.upgrade(cfg, "head")
    for table in TABLES:
        assert _table_exists(scratch_url, table), table
    meta = asyncio.run(
        _rows(
            scratch_url,
            "SELECT id, generation, names_sha256, synced_at "
            "FROM chatroom_identity_registry_meta",
        )
    )
    assert meta == [(1, None, None, None)]

    command.downgrade(cfg, "0014")
    for table in TABLES:
        assert not _table_exists(scratch_url, table), table
    # 0014 is untouched.
    assert _table_exists(scratch_url, "message_idempotency_keys")

    command.upgrade(cfg, "head")
    meta = asyncio.run(
        _rows(scratch_url, "SELECT id, generation FROM chatroom_identity_registry_meta")
    )
    assert meta == [(1, None)]
