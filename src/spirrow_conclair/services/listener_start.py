"""Record and read when the declaration listener last started (0018).

``main.lifespan`` calls ``record_listener_start`` once per startup, right
before it serves, and fails its startup if the write fails: a start that is
not recorded would leave an older ``started_at`` behind, which step 7c would
read as a long uptime. ``spirrow-conclair.service`` already needs the database
at every start (its ``ExecStartPre`` runs ``alembic upgrade head``), so this
adds no new way for it to fail to start.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models.listener_start import ListenerStart

DECLARATION_LISTENER = "declaration"


async def record_listener_start(session: AsyncSession, listener: str) -> None:
    """Upsert ``listener``'s row with the database clock (caller commits)."""
    stmt = pg_insert(ListenerStart).values(listener=listener, started_at=func.clock_timestamp())
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ListenerStart.listener],
            set_={"started_at": stmt.excluded.started_at},
        )
    )


async def listener_started_at(session: AsyncSession, listener: str) -> datetime | None:
    """The recorded start of ``listener``, or ``None`` when none is recorded."""
    value: datetime | None = await session.scalar(
        select(ListenerStart.started_at).where(ListenerStart.listener == listener)
    )
    return value


__all__ = ["DECLARATION_LISTENER", "listener_started_at", "record_listener_start"]
