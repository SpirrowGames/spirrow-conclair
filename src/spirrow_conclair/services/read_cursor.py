"""The per-identity read cursor: the forward-only rule and its writers.

The explicit ``mark_read`` route keeps its own transaction in
``api/read_cursor.py``. The automatic advances added by
T-identity-required-and-auto-read-cursor PR2 (design v1 §3 / v2 §3-§4,
msg-062 / msg-064; ruling msg-061 D-3 / D-4) live here so the read route,
the two write paths and ``read-all`` share one statement:

* ``contiguous_read_target`` -- pure: how far a read may move the cursor.
* ``cursor_upsert`` -- the conditional upsert every writer uses. The
  database, not a read before it, keeps the cursor forward-only.
* ``advance_cursor`` -- one thread, one identity; emits ``mark_read`` only
  when the upsert returned a row.
* ``advance_after_read`` / ``advance_after_post`` -- the two automatic
  callers. Both do nothing for a missing or unregistered identity, so a
  mistyped name never gets a cursor row (v1 §2, msg-083).
* ``read_all`` -- D-4, one statement for the whole project.

Note: an earlier ``compute_unread_count`` helper was removed here in
favor of doing the count in SQL: ``msg_id`` is allocated project-wide
and shared across threads, so any pure-Python arithmetic on
``parse(latest) - parse(cursor)`` over-counts msgs from sibling
threads. The per-thread count is computed inside
``api/read_cursor.list_unread``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import TIMESTAMP, BigInteger, ColumnElement, Text, cast, func, literal, select
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models import ActorReadCursor, ChatroomEvent, Message, Thread
from spirrow_conclair.services.identity import is_registered
from spirrow_conclair.services.msg_id_allocator import format_msg_id, parse_msg_id
from spirrow_conclair.services.thread_rollup import msg_num_expr

#: ``details.via`` of a ``mark_read`` event (design v1 §3, msg-062).
ReadVia = Literal["get_thread", "post", "explicit"]


def should_advance_cursor(
    current: str | None,
    requested: str,
) -> bool:
    """Return True iff ``requested`` is strictly newer than ``current``.

    The explicit route uses this to short-circuit a rewind as
    ``advanced=False`` without a write. It is a fast path only: the
    conditional upsert in ``cursor_upsert`` is what keeps the cursor
    forward-only when two writers race.

    Note: this is the one case where project-wide ``msg_id`` numeric
    comparison is the correct semantics. The cursor is always advanced
    to a msg known to be in this thread, so comparing two project-wide
    values that are both in the same thread answers "is the new position
    strictly newer".
    """
    if current is None:
        return True
    return parse_msg_id(requested) > parse_msg_id(current)


def contiguous_read_target(
    cursor_num: int | None,
    thread_nums: Iterable[int],
    returned_nums: Iterable[int],
) -> int | None:
    """How far a read that returned ``returned_nums`` may move the cursor.

    Walk this thread's msg numbers after the cursor in ascending order and
    stop at the first one the read did not return; the answer is the last
    one before it (design v1 §3 rule, v2 §3 "途切れの判定"). ``None`` when
    the first msg after the cursor was not returned, or there is none.

    ``thread_nums`` may hold msgs at or before the cursor and msgs posted
    after the read; neither can move the answer past a msg the read did not
    return. The answer is always a member of ``returned_nums``, so a msg
    posted after the body was read is never marked read (Obj-1-4, msg-063).
    Pinned by ``tests/unit/test_read_cursor.py``.
    """
    returned = set(returned_nums)
    floor = cursor_num if cursor_num is not None else 0
    target: int | None = None
    for n in sorted(set(thread_nums)):
        if n <= floor:
            continue
        if n not in returned:
            break
        target = n
    return target


def seen_range_joins_cursor(
    cursor_num: int | None,
    seen_from_num: int,
    thread_nums: Iterable[int],
) -> bool:
    """Does a read that began at ``seen_from_num`` join the cursor?

    True iff none of ``thread_nums`` (this thread's msg numbers) lies
    strictly between the cursor (0 when there is none) and
    ``seen_from_num``. A range that starts at or before the cursor
    overlaps what is already read and joins it. Numbers of other threads'
    msgs must not be passed in: msg ids are project-wide, so a jump in the
    numbering is not an unread msg (T-conclair-read-advance-none-and-
    ranged-mark-read v0.1 B-3). Pinned by ``tests/unit/test_read_cursor.py::
    test_seen_range_joins_cursor``.
    """
    floor = cursor_num if cursor_num is not None else 0
    return not any(floor < n < seen_from_num for n in thread_nums)


def msg_id_sql(num: ColumnElement[int]) -> ColumnElement[str]:
    """SQL twin of ``format_msg_id``: ``msg-`` + at least 3 zero-padded digits.

    ``greatest`` because ``lpad`` truncates a longer string to the width.
    Pinned against ``format_msg_id`` by ``tests/integration/
    test_api_auto_read.py::test_msg_id_sql_matches_format_msg_id``.
    """
    text_num = cast(num, Text)
    return literal("msg-", Text) + func.lpad(text_num, func.greatest(3, func.length(text_num)), "0")


def cursor_upsert(values: Any) -> Insert:
    """``INSERT .. ON CONFLICT DO UPDATE .. WHERE stored < new``.

    ``values`` is a dict for one row or a SELECT for many (``read_all``).
    The WHERE compares the numeric part, so an older or equal position
    updates nothing and RETURNING yields no row for it (design v2 §3).
    Pinned by ``tests/integration/test_api_read_cursor.py::
    test_concurrent_first_reads_keep_the_newer_cursor``.
    """
    cols = ["project", "identity_name", "thread_id", "last_read_msg_id", "updated_at"]
    if isinstance(values, dict):
        ins = pg_insert(ActorReadCursor).values(**values)
    else:
        ins = pg_insert(ActorReadCursor).from_select(cols, values)
    return ins.on_conflict_do_update(
        index_elements=[
            ActorReadCursor.project,
            ActorReadCursor.identity_name,
            ActorReadCursor.thread_id,
        ],
        set_={
            "last_read_msg_id": ins.excluded.last_read_msg_id,
            "updated_at": ins.excluded.updated_at,
        },
        where=(
            cast(func.substring(ActorReadCursor.last_read_msg_id, 5), BigInteger)
            < cast(func.substring(ins.excluded.last_read_msg_id, 5), BigInteger)
        ),
    )


def mark_read_details(
    observed_from: str | None, to: str, via: ReadVia
) -> dict[str, Any]:
    """``details`` of every ``mark_read`` event; the one place its shape lives.

    ``observed_from`` is the cursor this writer read *before* its write, not
    the value the write replaced. The read takes no lock, so a concurrent
    advance can commit between it and the upsert; the event then names an
    older position than the row actually held (PR #45 gate round 1). It is
    named for what it is rather than as the transition's predecessor
    (``from``, the name before that review). The cursor's own value stays
    exact: the conditional upsert decides it. Pinned by
    ``tests/integration/test_api_auto_read.py::
    test_observed_from_is_what_the_writer_read_not_the_replaced_row``.
    """
    return {"observed_from": observed_from, "to": to, "via": via}


async def current_cursor(
    session: AsyncSession, *, project: str, identity: str, thread_id: str
) -> str | None:
    return await session.scalar(
        select(ActorReadCursor.last_read_msg_id).where(
            ActorReadCursor.project == project,
            ActorReadCursor.identity_name == identity,
            ActorReadCursor.thread_id == thread_id,
        )
    )


async def advance_cursor(
    session: AsyncSession,
    *,
    project: str,
    identity: str,
    thread_id: str,
    target_msg_id: str,
    prev: str | None,
    via: ReadVia,
) -> bool:
    """Move one cursor to ``target_msg_id`` if that is forward; True if it moved.

    Must run inside the caller's transaction. The ``mark_read`` event is
    added only when the upsert returned a row, so a repeat or a lost race
    writes no event (design v2 §3). ``prev`` is the event's
    ``observed_from`` -- see ``mark_read_details`` for why it is not called
    the predecessor.
    """
    now = datetime.now(UTC)
    stmt = cursor_upsert(
        {
            "project": project,
            "identity_name": identity,
            "thread_id": thread_id,
            "last_read_msg_id": target_msg_id,
            "updated_at": now,
        }
    ).returning(ActorReadCursor.last_read_msg_id)
    if (await session.execute(stmt)).scalar_one_or_none() is None:
        return False
    session.add(
        ChatroomEvent(
            project=project,
            timestamp=now,
            actor=identity,
            action="mark_read",
            thread_id=thread_id,
            msg_id=target_msg_id,
            details=mark_read_details(prev, target_msg_id, via),
        )
    )
    return True


async def advance_after_read(
    session: AsyncSession,
    *,
    project: str,
    thread_id: str,
    identity: str | None,
    returned_msg_ids: Sequence[str],
    complete: bool,
) -> bool:
    """D-3 for ``get_thread``: advance over the msgs whose body was returned.

    ``complete`` says ``returned_msg_ids`` is every msg of the thread at the
    time of the read (``mode=full``, or ``summary`` on a thread that is not
    resolved). Otherwise the thread's msgs after the cursor are read, so a
    gap the read skipped stops the advance (``summary`` on a resolved
    thread returns only the decide). Must run inside a transaction the
    caller commits. Does nothing without a registered identity.
    """
    if not identity or not returned_msg_ids:
        return False
    if not await is_registered(session, identity):
        return False
    prev = await current_cursor(
        session, project=project, identity=identity, thread_id=thread_id
    )
    prev_num = parse_msg_id(prev) if prev is not None else None
    returned = [parse_msg_id(m) for m in returned_msg_ids]
    if complete:
        thread_nums: Iterable[int] = returned
    else:
        num = msg_num_expr()
        thread_nums = (
            await session.scalars(
                select(num).where(
                    Message.project == project,
                    Message.thread_id == thread_id,
                    num > (prev_num or 0),
                )
            )
        ).all()
    target = contiguous_read_target(prev_num, thread_nums, returned)
    if target is None:
        return False
    return await advance_cursor(
        session,
        project=project,
        identity=identity,
        thread_id=thread_id,
        target_msg_id=format_msg_id(target),
        prev=prev,
        via="get_thread",
    )


async def advance_after_post(
    session: AsyncSession,
    *,
    project: str,
    thread_id: str,
    author: str,
    msg_id: str,
) -> bool:
    """D-3 for a write: the author's cursor moves to their own msg.

    Called inside the post's own transaction, after the msg row was added,
    so the msg and the cursor commit or roll back together. Does nothing for
    an unregistered author.
    """
    if not author or not await is_registered(session, author):
        return False
    prev = await current_cursor(
        session, project=project, identity=author, thread_id=thread_id
    )
    return await advance_cursor(
        session,
        project=project,
        identity=author,
        thread_id=thread_id,
        target_msg_id=msg_id,
        prev=prev,
        via="post",
    )


async def read_all(
    session: AsyncSession, *, project: str, identity: str
) -> tuple[int, int]:
    """D-4: every thread of ``project`` read up to its newest msg.

    One statement, so "the newest msg" is that statement's snapshot (design
    v2 §4): the threads counted and the cursors upserted come from the same
    snapshot. Returns ``(threads_seen, advanced)``: ``threads_seen`` is the
    threads with a msg, ``advanced`` the cursors that actually moved. Must
    run inside a transaction; the caller writes the single
    ``mark_read_bulk`` event when ``advanced > 0``.
    """
    now = datetime.now(UTC)
    in_project = (Thread.project == project, Thread.last_msg_num.is_not(None))
    src = select(
        Thread.project,
        literal(identity, Text),
        Thread.thread_id,
        msg_id_sql(Thread.last_msg_num),
        # Typed: asyncpg binds a parameter by its declared type, and the
        # column is timestamptz.
        literal(now, TIMESTAMP(timezone=True)),
    ).where(*in_project)
    upserted = (
        cursor_upsert(src).returning(ActorReadCursor.thread_id).cte("upserted")
    )
    stmt = select(
        select(func.count()).select_from(Thread).where(*in_project).scalar_subquery(),
        select(func.count()).select_from(upserted).scalar_subquery(),
    )
    row = (await session.execute(stmt)).one()
    return int(row[0]), int(row[1])
