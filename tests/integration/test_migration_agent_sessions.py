"""Migration round-trip for 0012_agent_sessions (T45 PR1, DoD).

Same throw-away-database approach as ``test_migration_disposition``, and the
scratch fixture is duplicated for the reason that file gives.

Sync test on purpose: alembic's env.py calls ``asyncio.run()`` internally.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command

SCRATCH_DB = "conclair_migtest_agent_sessions"
SOURCE_CHECK = "agent_sessions_source_check"
LOOP_SESSION_ID_CHECK = "agent_sessions_loop_session_id_check"


async def _exec_autocommit(url: str, statement: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


async def _scalar(url: str, statement: str, params: dict[str, str]) -> object:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return await conn.scalar(text(statement), params)
    finally:
        await engine.dispose()


def _scalar_table_exists(url: str, table: str) -> bool:
    found = asyncio.run(
        _scalar(
            url,
            "SELECT 1 FROM information_schema.tables WHERE table_name = :t",
            {"t": table},
        )
    )
    return found is not None


def _table_exists(url: str) -> bool:
    return _scalar_table_exists(url, "agent_sessions")


def _constraint_exists(url: str, name: str) -> bool:
    found = asyncio.run(_scalar(url, "SELECT 1 FROM pg_constraint WHERE conname = :n", {"n": name}))
    return found is not None


def _index_exists(url: str, name: str) -> bool:
    found = asyncio.run(_scalar(url, "SELECT 1 FROM pg_indexes WHERE indexname = :n", {"n": name}))
    return found is not None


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
        # env.py reads DATABASE_URL, so restore it before the next test's
        # fixtures run.
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        asyncio.run(_exec_autocommit(database_url, f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"'))


def test_0012_upgrade_downgrade_upgrade(scratch_url: str) -> None:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    command.upgrade(cfg, "head")
    assert _table_exists(scratch_url)
    assert _constraint_exists(scratch_url, SOURCE_CHECK)
    assert _constraint_exists(scratch_url, LOOP_SESSION_ID_CHECK)
    assert _index_exists(scratch_url, "idx_agent_sessions_identity")
    assert _index_exists(scratch_url, "idx_agent_sessions_project")

    command.downgrade(cfg, "0011")
    assert not _table_exists(scratch_url)
    assert not _constraint_exists(scratch_url, LOOP_SESSION_ID_CHECK)
    assert not _index_exists(scratch_url, "idx_agent_sessions_identity")
    # The previous revisions are untouched: 0011 (active_summon) and 0010.
    assert _scalar_table_exists(scratch_url, "project_summon_history")
    assert _constraint_exists(scratch_url, "messages_disposition_shape_check")

    command.upgrade(cfg, "head")
    assert _table_exists(scratch_url)
    assert _constraint_exists(scratch_url, LOOP_SESSION_ID_CHECK)


def test_0012_refuses_a_loop_row_without_session_id(scratch_url: str) -> None:
    """msg-1322: a loop row stored with NULL would make NULL "match" NULL."""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    command.upgrade(cfg, "head")

    insert = (
        "INSERT INTO agent_sessions (cc_session_uuid, project, source, "
        "mindwire_session_id, started_at, last_declared_at) VALUES "
        "('{u}', 'p', '{s}', {m}, now(), now())"
    )
    with pytest.raises(IntegrityError):
        asyncio.run(_exec_autocommit(scratch_url, insert.format(u="u-1", s="loop", m="NULL")))
    with pytest.raises(IntegrityError):
        asyncio.run(_exec_autocommit(scratch_url, insert.format(u="u-2", s="other", m="'x'")))
    # The two legal shapes go in.
    asyncio.run(_exec_autocommit(scratch_url, insert.format(u="u-3", s="loop", m="'x'")))
    asyncio.run(_exec_autocommit(scratch_url, insert.format(u="u-4", s="hook", m="NULL")))


def _column_exists(url: str, table: str, column: str) -> bool:
    found = asyncio.run(
        _scalar(
            url,
            "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = :c",
            {"t": table, "c": column},
        )
    )
    return found is not None


LIVENESS_CHECK = "agent_sessions_liveness_interval_check"


def test_0017_upgrade_downgrade_upgrade(scratch_url: str) -> None:
    """T-conclair-operator-end-stage2-prereqs: liveness_interval_s."""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    command.upgrade(cfg, "head")
    assert _column_exists(scratch_url, "agent_sessions", "liveness_interval_s")
    assert _constraint_exists(scratch_url, LIVENESS_CHECK)

    command.downgrade(cfg, "0016")
    assert not _column_exists(scratch_url, "agent_sessions", "liveness_interval_s")
    assert not _constraint_exists(scratch_url, LIVENESS_CHECK)
    assert _scalar_table_exists(scratch_url, "agent_session_operator_ends")

    command.upgrade(cfg, "head")
    assert _column_exists(scratch_url, "agent_sessions", "liveness_interval_s")


@pytest.mark.parametrize("bad", [0, -1])
def test_0017_refuses_a_non_positive_interval(scratch_url: str, bad: int) -> None:
    """On an otherwise valid loop row, so only the ``> 0`` term can refuse it
    (PR #50 gate round 2, finding 3)."""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    command.upgrade(cfg, "head")
    with pytest.raises(IntegrityError):
        asyncio.run(
            _exec_autocommit(
                scratch_url,
                "INSERT INTO agent_sessions (cc_session_uuid, project, source, "
                "mindwire_session_id, started_at, last_declared_at, liveness_interval_s) "
                f"VALUES ('u-bad', 'p', 'loop', 'ms', now(), now(), {bad})",
            )
        )


def test_0017_refuses_an_interval_on_a_hook_row(scratch_url: str) -> None:
    """Only a loop row may carry the contract's N (PR #50 gate round 1,
    finding 4); a loop row with 300 is accepted."""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    command.upgrade(cfg, "head")
    with pytest.raises(IntegrityError):
        asyncio.run(
            _exec_autocommit(
                scratch_url,
                "INSERT INTO agent_sessions (cc_session_uuid, project, source, "
                "started_at, last_declared_at, liveness_interval_s) "
                "VALUES ('u-hook', 'p', 'hook', now(), now(), 300)",
            )
        )
    asyncio.run(
        _exec_autocommit(
            scratch_url,
            "INSERT INTO agent_sessions (cc_session_uuid, project, source, "
            "mindwire_session_id, started_at, last_declared_at, liveness_interval_s) "
            "VALUES ('u-loop', 'p', 'loop', 'ms', now(), now(), 300)",
        )
    )


def test_0018_upgrade_downgrade_upgrade(scratch_url: str) -> None:
    """listener_starts (PR #50 gate round 1, finding 2)."""
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    command.upgrade(cfg, "head")
    assert _scalar_table_exists(scratch_url, "listener_starts")
    # Every other column is valid, so only the listener CHECK can refuse it
    # (PR #51 gate round 1, finding 4); the valid row below is the control.
    with pytest.raises(IntegrityError) as info:
        asyncio.run(
            _exec_autocommit(
                scratch_url,
                "INSERT INTO listener_starts (listener, started_at, last_seen_at, writer_id) "
                "VALUES ('other', now(), now(), 'w')",
            )
        )
    assert "listener_starts_listener_check" in str(info.value)
    asyncio.run(
        _exec_autocommit(
            scratch_url,
            "INSERT INTO listener_starts (listener, started_at, last_seen_at, writer_id) "
            "VALUES ('declaration', now(), now(), 'w')",
        )
    )
    command.downgrade(cfg, "0017")
    assert not _scalar_table_exists(scratch_url, "listener_starts")
    assert _column_exists(scratch_url, "agent_sessions", "liveness_interval_s")
    command.upgrade(cfg, "head")
    assert _scalar_table_exists(scratch_url, "listener_starts")
