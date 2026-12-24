"""Migration 0019 pre-flight across upgrade -> use -> downgrade -> upgrade.

Same throw-away-database approach as ``test_migration_summon``. A thread the
relay opened itself (its opening msg, named by ``created_by_msg`` and not
necessarily msg-001 since msg-ids are per project, carries server-written
``relay_origin`` of an open kind) keeps the reserved tag through a downgrade and must not block the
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


def _thread(
    url: str, thread_id: str, *, msg_id: str, kind: str | None, tagged: bool = True
) -> None:
    """A thread opened by ``msg_id``; ``created_by_msg`` names that same msg.

    ``(project, msg_id)`` is the msg key and msg-ids are allocated per
    project, so an opening msg is ``msg-001`` only for a project's first thread.
    """
    tags = '["relay-opened"]' if tagged else "[]"
    asyncio.run(
        _exec(
            url,
            "INSERT INTO threads (project, thread_id, title, owner, status, created_at, "
            f"created_by_msg, tags) VALUES ('p', '{thread_id}', 't', 'Bohr', 'active', now(), "
            f"'{msg_id}', '{tags}')",
        )
    )
    _msg(url, thread_id, msg_id=msg_id, kind=kind)


def _msg(url: str, thread_id: str, *, msg_id: str, kind: str | None) -> None:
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
    # An ordinary thread first, so the relay openings get later msg-ids.
    _thread(scratch_url, "T-plain", msg_id="msg-001", kind=None, tagged=False)
    _msg(scratch_url, "T-plain", msg_id="msg-002", kind=None)
    _thread(scratch_url, "T-stage1", msg_id="msg-003", kind="open")
    _thread(scratch_url, "T-stage2", msg_id="msg-004", kind="approved-open")
    command.downgrade(cfg, "0018")
    command.upgrade(cfg, "head")  # legitimate relay-opened threads: no abort

    command.downgrade(cfg, "0018")
    # Correctly linked (created_by_msg = its own msg) but no relay provenance.
    _thread(scratch_url, "T-forged", msg_id="msg-005", kind=None)
    # Provenance on a later msg, not on the opening one, does not count.
    _thread(scratch_url, "T-late", msg_id="msg-006", kind=None)
    _msg(scratch_url, "T-late", msg_id="msg-007", kind="open")
    with pytest.raises(RuntimeError) as exc:
        command.upgrade(cfg, "head")
    message = str(exc.value)
    assert "p/T-forged" in message
    assert "p/T-late" in message
    assert "T-stage1" not in message
    assert "T-stage2" not in message
