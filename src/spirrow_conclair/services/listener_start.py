"""The declaration listener's availability record (0018).

``main.lifespan`` calls ``record_listener_start`` once per startup, right
before it serves, and fails its startup if the write fails (its
``ExecStartPre`` already needs the database, so this adds no new way to fail
to start). While it serves, ``main`` calls ``record_listener_heartbeat``
every ``HEARTBEAT_INTERVAL_S``.

Step 7c of ``session_operator_end`` reads the record through
``listener_availability`` and treats the listener as continuously available
since ``started_at`` only while ``last_seen_at`` is at most
``AVAILABILITY_GAP_S`` old. A heartbeat that finds a gap longer than that
starts a new window. ``main`` also starts a new window after a failed beat
or a failed declaration request, so short outages do not add up
inside one window (PR #50 gate round 3). An outage that fails neither a
beat nor a declaration request reaching this listener goes unseen; it
refused no declaration that reached it.

Both writes evaluate ``clock_timestamp()`` after the conflicting row's lock
is held, so a lock wait never backdates them: the start in its
``ON CONFLICT DO UPDATE`` branch (PR #50 gate round 2, finding 2; pinned by
tests/integration/test_api_operator_end.py::test_contended_listener_start_reads_the_clock_after_the_wait),
the heartbeat by taking the row lock first and then reading the clock once
(a plain UPDATE can compute its values before it waits; PR #51
gate round 1, finding 2; pinned by
tests/integration/test_api_operator_end.py::test_contended_heartbeat_reads_the_clock_after_the_wait).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models.listener_start import DECLARATION_LISTENER, ListenerStart

HEARTBEAT_INTERVAL_S = 10
#: An older heartbeat means not available; a heartbeat committed longer
#: after the previous one opens a new window (pinned by
#: tests/integration/test_api_operator_end.py::test_heartbeat_restarts_the_window_only_after_a_gap).
AVAILABILITY_GAP_S = HEARTBEAT_INTERVAL_S * 3 // 2


@dataclass(frozen=True)
class ListenerAvailability:
    started_at: datetime
    last_seen_at: datetime
    writer_id: str


async def record_listener_start(session: AsyncSession, listener: str, writer_id: str) -> None:
    """Open a new availability window owned by ``writer_id`` (caller commits)."""
    stmt = pg_insert(ListenerStart).values(
        listener=listener,
        started_at=func.clock_timestamp(),
        last_seen_at=func.clock_timestamp(),
        writer_id=writer_id,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ListenerStart.listener],
            # Not EXCLUDED.*: those were evaluated before any lock wait.
            set_={
                "started_at": func.clock_timestamp(),
                "last_seen_at": func.clock_timestamp(),
                "writer_id": writer_id,
            },
        )
    )


async def record_listener_heartbeat(session: AsyncSession, listener: str, writer_id: str) -> None:
    """Advance ``last_seen_at`` of the row ``writer_id`` owns; after a gap,
    also restart the window. When the row is missing or another writer owns
    it, write a start instead, so a change of writer always opens a new
    window (caller commits).

    This only cuts the window on a writer change it can observe. It relies on
    the declaration listener being a single process: a second process that
    serves declarations but cannot write heartbeats would keep its failure to
    itself while this writer keeps confirming (design v2.6, advisory 3).
    """
    # 1. Take the row lock (creating the row if missing) with a no-op
    #    conflict update: whatever waits, waits here.
    # 2. Read the DB clock once, after the lock is held.
    # 3. Decide the gap and publish the heartbeat with that one reading, so
    #    the gap judged is the gap stored (PR #51 gate round 2, finding 1;
    #    pinned by
    #    tests/integration/test_api_operator_end.py::test_heartbeat_gap_and_stored_time_use_one_clock_reading).
    #    The UPDATE runs under the lock already held, so it never waits.
    await session.execute(
        pg_insert(ListenerStart)
        .values(
            listener=listener,
            started_at=func.clock_timestamp(),
            last_seen_at=func.clock_timestamp(),
            writer_id=writer_id,
        )
        .on_conflict_do_update(
            index_elements=[ListenerStart.listener],
            set_={"listener": ListenerStart.listener},
        )
    )
    now = await _locked_clock(session)
    await session.execute(
        update(ListenerStart)
        .where(ListenerStart.listener == listener)
        .values(
            started_at=case(
                (
                    or_(
                        ListenerStart.writer_id != writer_id,
                        ListenerStart.last_seen_at < now - timedelta(seconds=AVAILABILITY_GAP_S),
                    ),
                    now,
                ),
                else_=ListenerStart.started_at,
            ),
            last_seen_at=now,
            writer_id=writer_id,
        )
        .execution_options(synchronize_session=False)
    )


async def _locked_clock(session: AsyncSession) -> datetime:
    """The DB clock, read once by ``record_listener_heartbeat`` after it holds
    the row lock (a seam so a test can pin the reading)."""
    found = await session.scalar(select(func.clock_timestamp()))
    assert isinstance(found, datetime)
    return found


async def listener_availability(
    session: AsyncSession, listener: str
) -> ListenerAvailability | None:
    """The record of ``listener``, or ``None`` when there is none."""
    found = (
        await session.execute(
            select(
                ListenerStart.started_at, ListenerStart.last_seen_at, ListenerStart.writer_id
            ).where(
                ListenerStart.listener == listener
            )
        )
    ).first()
    if found is None:
        return None
    return ListenerAvailability(found[0], found[1], found[2])


def continuously_available_for(
    record: ListenerAvailability | None, db_now: datetime
) -> timedelta | None:
    """How long the listener has been continuously available at ``db_now``,
    or ``None`` when it is not available now (no record, or the last
    heartbeat is more than ``AVAILABILITY_GAP_S`` old). Pure."""
    if record is None:
        return None
    if db_now - record.last_seen_at > timedelta(seconds=AVAILABILITY_GAP_S):
        return None
    return db_now - record.started_at


__all__ = [
    "AVAILABILITY_GAP_S",
    "DECLARATION_LISTENER",
    "HEARTBEAT_INTERVAL_S",
    "ListenerAvailability",
    "continuously_available_for",
    "listener_availability",
    "record_listener_heartbeat",
    "record_listener_start",
]
