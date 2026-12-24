"""Read cursor endpoints (mark_read / inbox).

POST /v1/projects/{project}/threads/{thread_id}/read  — advance the
        per-identity cursor for this thread.
GET  /v1/projects/{project}/unread                    — inbox for an
        identity: list threads with at least one unread msg.
POST /v1/projects/{project}/read-all                  — every thread of
        the project read up to its newest msg, in one statement (D-4).
"""

from __future__ import annotations

from datetime import UTC, datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Path, Query, status
from sqlalchemy import BigInteger, cast, func, nulls_last, or_, select, true

from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import ChatroomIntegrityError, ChatroomNotFoundError
from spirrow_conclair.models import ActorReadCursor, ChatroomEvent, Message, Thread
from spirrow_conclair.schemas import (
    MarkReadRequest,
    MarkReadResponse,
    ReadAllRequest,
    ReadAllResponse,
    UnreadListResponse,
    UnreadThreadItem,
)
from spirrow_conclair.services.identity import ViaHttp, is_registered, note_identity
from spirrow_conclair.services.msg_id_allocator import format_msg_id, parse_msg_id
from spirrow_conclair.services.read_cursor import (
    cursor_upsert,
    mark_read_details,
    read_all,
    should_advance_cursor,
)
from spirrow_conclair.services.thread_rollup import msg_num_expr

router = APIRouter(prefix="/v1/projects/{project}", tags=["read_cursor"])

ProjectPath = Annotated[str, Path(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, Path(min_length=1, max_length=200)]


# --- POST /threads/{thread_id}/read --------------------------------------


@router.post(
    "/threads/{thread_id}/read",
    status_code=status.HTTP_200_OK,
    response_model=MarkReadResponse,
    summary=(
        "Advance the per-identity read cursor for this thread "
        "(monotonic forward-only)"
    ),
)
async def mark_read(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: MarkReadRequest,
    session: SessionDep,
    via_http: ViaHttp = False,
) -> MarkReadResponse:
    if via_http:
        await note_identity(session, route="mark_read", identity=body.identity_name)
    now = datetime.now(timezone.utc)

    async with session.begin():
        # 1. Thread exists?
        thread = await session.scalar(
            select(Thread).where(
                Thread.project == project, Thread.thread_id == thread_id
            )
        )
        if thread is None:
            raise ChatroomNotFoundError(
                f"Thread '{thread_id}' not found in project '{project}'",
                details={"project": project, "thread_id": thread_id},
            )

        # 2. Resolve the target msg_id. Empty / None -> latest. The
        # latest is the numeric max msg_id within this thread (same
        # numeric ordering convention as msg_id_allocator).
        requested = (body.up_to_msg_id or "").strip()
        if not requested:
            target_msg_id = await session.scalar(
                select(Message.msg_id)
                .where(
                    Message.project == project,
                    Message.thread_id == thread_id,
                )
                .order_by(
                    cast(func.substring(Message.msg_id, 5), BigInteger).desc()
                )
                .limit(1)
            )
            if target_msg_id is None:
                # A thread without any msg shouldn't exist (open_thread
                # always inserts the propose), but guard the route to be
                # explicit instead of surfacing a None later.
                raise ChatroomIntegrityError(
                    f"Thread '{thread_id}' has no messages",
                    details={"project": project, "thread_id": thread_id},
                )
        else:
            # Explicit value: validate the msg_id lives in this thread.
            target_msg_id = await session.scalar(
                select(Message.msg_id).where(
                    Message.project == project,
                    Message.thread_id == thread_id,
                    Message.msg_id == requested,
                )
            )
            if target_msg_id is None:
                raise ChatroomIntegrityError(
                    f"msg_id '{requested}' is not in thread '{thread_id}'",
                    details={
                        "project": project,
                        "thread_id": thread_id,
                        "msg_id": requested,
                    },
                )

        # 2b. Ranged read (v0.1 B-2): `seen_from_msg_id` needs an explicit
        # end, must be in this thread, and must not come after the end.
        # A supplied value is a range start even when blank: blank is refused
        # rather than read as "no range", which would take the unranged path
        # and mark read what the range was meant to protect (PR #55 gate
        # round 1). Pinned by tests/integration/test_api_read_advance.py::
        # test_blank_range_start_is_refused_and_writes_nothing.
        seen_from = body.seen_from_msg_id
        if seen_from is not None:
            seen_from = seen_from.strip()
            if not seen_from:
                raise ChatroomIntegrityError(
                    "seen_from_msg_id, when supplied, must name a msg",
                    details={"project": project, "thread_id": thread_id},
                )
            if not requested:
                raise ChatroomIntegrityError(
                    "seen_from_msg_id requires an explicit up_to_msg_id",
                    details={
                        "project": project,
                        "thread_id": thread_id,
                        "seen_from_msg_id": seen_from,
                    },
                )
            in_thread = await session.scalar(
                select(Message.msg_id).where(
                    Message.project == project,
                    Message.thread_id == thread_id,
                    Message.msg_id == seen_from,
                )
            )
            if in_thread is None:
                raise ChatroomIntegrityError(
                    f"msg_id '{seen_from}' is not in thread '{thread_id}'",
                    details={
                        "project": project,
                        "thread_id": thread_id,
                        "msg_id": seen_from,
                    },
                )
            if parse_msg_id(seen_from) > parse_msg_id(target_msg_id):
                raise ChatroomIntegrityError(
                    "seen_from_msg_id must not come after up_to_msg_id",
                    details={
                        "project": project,
                        "thread_id": thread_id,
                        "seen_from_msg_id": seen_from,
                        "up_to_msg_id": target_msg_id,
                    },
                )

        # 3. Current cursor (may be absent for never-read threads). Not
        # locked: step 5's conditional UPSERT is what keeps the cursor
        # forward-only. The value read here is the audit event's
        # `observed_from`; under a concurrent advance of the same cursor it
        # can be older than the row step 5 actually replaced, which is why it
        # is not called the predecessor (services.read_cursor.mark_read_details).
        existing = await session.scalar(
            select(ActorReadCursor).where(
                ActorReadCursor.project == project,
                ActorReadCursor.identity_name == body.identity_name,
                ActorReadCursor.thread_id == thread_id,
            )
        )

        # 4. Monotonic-forward gate. The user picked "rewind = silent
        # no-op": when the requested position is not strictly newer than
        # the current cursor, we return advanced=False without touching
        # the row or emitting an audit event.
        current = existing.last_read_msg_id if existing else None
        if not should_advance_cursor(current, target_msg_id):
            return MarkReadResponse(
                project=project,
                identity_name=body.identity_name,
                thread_id=thread_id,
                last_read_msg_id=current,
                updated_at=existing.updated_at,
                advanced=False,
            )

        # 4b. Ranged read: move only if the range joins the cursor, i.e. no
        # msg of this thread lies after the cursor and before `seen_from`
        # (v0.1 B-3). Otherwise write nothing and say so (`skipped="gap"`).
        #
        # The cursor read above is unlocked. The design's argument (v0.1
        # B-4): the cursor only moves forward (step 5's upsert), so a
        # concurrent advance shrinks the interval checked here and a range
        # that joined still joins. Whether a msg numbered below `seen_from`
        # could become visible only after this check was answered by reading
        # the allocator, not by a test (read at fb5f857 on 2026-12-24):
        # `allocate_next_msg_id` takes `pg_advisory_xact_lock(hashtext(
        # project))`, released at commit, before choosing the next number.
        cursor_num = parse_msg_id(current) if current is not None else None
        if seen_from is not None:
            # The one definition of the gap: a msg of THIS thread strictly
            # between the cursor (0 when absent) and `seen_from`. Other
            # threads' msgs are not counted -- msg ids are project-wide, so a
            # jump in the numbering is not an unread msg.
            num = msg_num_expr()
            gap = await session.scalar(
                select(num)
                .where(
                    Message.project == project,
                    Message.thread_id == thread_id,
                    num > (cursor_num if cursor_num is not None else 0),
                    num < parse_msg_id(seen_from),
                )
                .limit(1)
            )
            if gap is not None:
                return MarkReadResponse(
                    project=project,
                    identity_name=body.identity_name,
                    thread_id=thread_id,
                    last_read_msg_id=current,
                    updated_at=existing.updated_at if existing else None,
                    advanced=False,
                    skipped="gap",
                )

        # 5. Conditional UPSERT: the database, not the read above, is what
        # keeps the cursor forward-only (T-identity-required-and-auto-read-
        # cursor v2 §3, msg-064). Two requests for the same cursor can both
        # pass step 4; whichever writes second is compared, in the WHERE,
        # against the row the first committed (for a first read, the loser of
        # the insert lands in ON CONFLICT). An older value then updates
        # nothing and RETURNING yields no row. Pinned by tests/integration/test_api_read_cursor.py::
        # test_concurrent_first_reads_keep_the_newer_cursor.
        prev_cursor = current
        stmt = cursor_upsert(
            {
                "project": project,
                "identity_name": body.identity_name,
                "thread_id": thread_id,
                "last_read_msg_id": target_msg_id,
                "updated_at": now,
            }
        ).returning(ActorReadCursor.last_read_msg_id)
        advanced_to = (await session.execute(stmt)).scalar_one_or_none()
        if advanced_to is None:
            # Lost the first-insert race to a newer (or equal) position: the
            # row is unchanged, so report it as the no-op it is.
            winner = await session.scalar(
                select(ActorReadCursor).where(
                    ActorReadCursor.project == project,
                    ActorReadCursor.identity_name == body.identity_name,
                    ActorReadCursor.thread_id == thread_id,
                ).execution_options(populate_existing=True)
            )
            if winner is None:  # ON CONFLICT fired, so the row exists
                raise ChatroomIntegrityError(
                    "read cursor vanished during mark_read",
                    details={"project": project, "thread_id": thread_id},
                )
            return MarkReadResponse(
                project=project,
                identity_name=body.identity_name,
                thread_id=thread_id,
                last_read_msg_id=winner.last_read_msg_id,
                updated_at=winner.updated_at,
                advanced=False,
            )

        # 6. Audit event (user picked "emit on advance"). Mirrors the
        # `status_transition` event shape so consumers can branch on
        # `action`.
        session.add(
            ChatroomEvent(
                project=project,
                timestamp=now,
                actor=body.identity_name,
                action="mark_read",
                thread_id=thread_id,
                msg_id=target_msg_id,
                details=mark_read_details(prev_cursor, target_msg_id, "explicit"),
            )
        )

    return MarkReadResponse(
        project=project,
        identity_name=body.identity_name,
        thread_id=thread_id,
        last_read_msg_id=target_msg_id,
        updated_at=now,
        advanced=True,
    )


# --- POST /read-all ------------------------------------------------------


@router.post(
    "/read-all",
    status_code=status.HTTP_200_OK,
    response_model=ReadAllResponse,
    summary="Advance this identity's cursor on every thread to its newest msg",
)
async def mark_all_read(
    project: ProjectPath,
    body: ReadAllRequest,
    session: SessionDep,
    via_http: ViaHttp = False,
) -> ReadAllResponse:
    """D-4 (msg-061): one statement, one ``mark_read_bulk`` event.

    Resolved threads are included. The event carries ``advanced`` and
    ``threads_seen`` and is written only when ``advanced > 0``, so a re-run
    adds nothing to the audit log (design v2 §4, msg-064). An identity that
    is not in the registry copy gets no rows: ``skipped="unknown"``.
    """
    if via_http:
        await note_identity(session, route="read_all", identity=body.identity_name)
    async with session.begin():
        if not await is_registered(session, body.identity_name):
            return ReadAllResponse(
                project=project,
                identity_name=body.identity_name,
                threads_seen=0,
                advanced=0,
                skipped="unknown",
            )
        threads_seen, advanced = await read_all(
            session, project=project, identity=body.identity_name
        )
        if advanced > 0:
            session.add(
                ChatroomEvent(
                    project=project,
                    timestamp=datetime.now(UTC),
                    actor=body.identity_name,
                    action="mark_read_bulk",
                    thread_id=None,
                    msg_id=None,
                    details={"advanced": advanced, "threads_seen": threads_seen},
                )
            )
    return ReadAllResponse(
        project=project,
        identity_name=body.identity_name,
        threads_seen=threads_seen,
        advanced=advanced,
    )


# --- GET /unread ---------------------------------------------------------


@router.get(
    "/unread",
    response_model=UnreadListResponse,
    summary=(
        "Inbox: threads with at least one msg the identity has not read"
    ),
)
async def list_unread(
    project: ProjectPath,
    session: SessionDep,
    identity_name: Annotated[str, Query(min_length=1, max_length=200)],
    include_resolved: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    via_http: ViaHttp = False,
) -> UnreadListResponse:
    if via_http:
        await note_identity(session, route="unread", identity=identity_name)
    # The cursor subquery is restricted to the requesting identity so
    # the LEFT JOIN below produces NULL when this identity has never
    # marked the thread read.
    cursor_q = (
        select(
            ActorReadCursor.thread_id.label("thread_id"),
            ActorReadCursor.last_read_msg_id.label("last_read_msg_id"),
        )
        .where(
            ActorReadCursor.project == project,
            ActorReadCursor.identity_name == identity_name,
        )
        .subquery("cursors")
    )

    # ``msg_id`` is allocated project-wide (msg_id_allocator) and shared
    # across threads in the same project, so per-thread aggregates MUST
    # be derived from rows that match ``messages.thread_id`` -- not from
    # numeric subtraction on the project-wide sequence, which would
    # count msgs from sibling threads. The per-thread counts below are
    # computed in SQL, inside the page query, not assembled in Python.
    msg_num = msg_num_expr()
    cursor_num = cast(
        func.substring(cursor_q.c.last_read_msg_id, 5), BigInteger
    )

    # The latest msg_id in *this* thread (for the response `latest_msg_id`
    # and the cursor-advance gate) is read straight off `threads`: it is the
    # stored activity key, the same column `GET /threads` ranks on, so the two
    # triage surfaces cannot drift apart. It used to be a GROUP BY over every
    # msg in the project, joined in -- see `services/thread_rollup` for what
    # that cost and why it moved.
    # Per-thread unread count: the msgs in this thread whose numeric msg_id
    # is strictly greater than the identity's cursor (all of them when the
    # cursor is null).
    #
    # Its cost is (threads that reach it) x (one evaluation each) x (msgs
    # scanned per evaluation), and the first two factors are what matter.
    # Measured before this shape (#30, CI `perf`, 300k msgs / 5k threads,
    # ~60 msgs per thread -- well under the "few hundred" this comment used
    # to assume): 636 ms per request, because the count was a correlated
    # scalar subquery placed in the SELECT list, the WHERE and the ORDER BY,
    # which Postgres planned as SubPlans and ran up to three times per
    # thread, for every thread, before LIMIT could apply. Per-thread size
    # was never the problem; thread count times evaluations was. Hence:
    #
    # - one LATERAL join, so the SELECT list, the WHERE and the ORDER BY all
    #   read the same per-row result (one evaluation per surviving thread);
    # - the `last_msg_num` pre-filter below, so caught-up threads never get
    #   counted at all.
    #
    # The join is INNER: `count(*)` always yields exactly one row, so outer
    # and inner are the same rows, and with `unread_count > 0` in the WHERE
    # INNER is the honest statement of what the row needs.
    # `tests/integration/test_thread_listing_scale.py::
    # test_unread_inbox_cost_breakdown` re-measures this and pins the plan
    # shape; if it reds, the premise above has moved.
    unread_lateral = (
        select(func.count().label("unread_count"))
        .select_from(Message)
        .where(
            Message.project == project,
            Message.thread_id == Thread.thread_id,
            msg_num > func.coalesce(cursor_num, 0),
        )
        .lateral("unread")
    )
    unread_count = unread_lateral.c.unread_count

    base = (
        select(
            Thread.thread_id.label("thread_id"),
            Thread.title.label("title"),
            Thread.status.label("status"),
            Thread.owner.label("owner"),
            Thread.created_at.label("created_at"),
            Thread.last_msg_num.label("latest_num"),
            cursor_q.c.last_read_msg_id.label("last_read_msg_id"),
            unread_count.label("unread_count"),
        )
        .select_from(Thread)
        .join(
            cursor_q,
            cursor_q.c.thread_id == Thread.thread_id,
            isouter=True,
        )
        .join(unread_lateral, true())
        .where(Thread.project == project)
    )
    if not include_resolved:
        base = base.where(Thread.status != "resolved")

    # Membership: a row is in the inbox iff `unread_count > 0`, counted from
    # `messages` (this subsumes the older "cursor NULL OR latest_num >
    # cursor_num" check). It reads the lateral's output column, so it adds
    # no evaluation.
    #
    # In front of it sits a cheap pre-filter on the stored activity key:
    # a thread whose newest msg is not past the cursor cannot have an
    # unread msg, so it never reaches the per-thread count. This is a
    # narrowing only, never the membership rule -- `unread_count > 0`
    # stays the contract, so a key that is too *high* (a deleted msg, a
    # hand repair) costs one wasted count and still cannot put a
    # zero-unread row in the inbox. A key that is too *low* would hide a
    # thread; the two write sites assign it in the msg's own transaction
    # and `stale_activity_key` audits it. Concurrent posts cannot leave it
    # low: `post_message_in_session` takes the thread row FOR UPDATE and
    # then the project's xact-scoped advisory lock before allocating, so
    # writers to one thread commit one at a time in msg_id order and the
    # last commit carries the highest number (`open_thread` creates the
    # row, so it has no competitor). A NULL key is let through to the
    # count rather than read as "no msgs": the integrity audit treats a
    # NULL on a thread that has msgs as stale, and the ordering below
    # already decides where such a row goes, so it must stay reachable.
    base = base.where(
        or_(
            Thread.last_msg_num.is_(None),
            Thread.last_msg_num > func.coalesce(cursor_num, 0),
        )
    )
    base = base.where(unread_count > 0)

    total = await session.scalar(
        select(func.count()).select_from(base.subquery())
    ) or 0

    rows = (
        await session.execute(
            base.order_by(
                # "Most unread first, then by thread recency" -- the
                # first page is the actionable surface. Recency here is
                # recency of *activity* (latest msg), not of creation:
                # ordering by created_at sank threads that are alive but
                # old below ones that are new and silent, which is the
                # opposite of what a triage surface owes the reader.
                # `last_msg_num` is a stored column on the row already
                # being read, so this key costs nothing to add -- and it
                # is the same key `GET /threads` ranks on.
                #
                # NULLS LAST is explicit because Postgres defaults a DESC
                # sort to NULLS FIRST, and the two triage surfaces must
                # not disagree about where an unranked row goes (the
                # listing already spells it out). A thread with no msgs
                # cannot reach here -- `unread_count > 0` excludes it --
                # so the reachable NULL is a *stale* key on a thread that
                # does have unread msgs, i.e. the one row whose rank is
                # known to be untrustworthy. NULLS FIRST would put exactly
                # that row at the top of the inbox.
                unread_count.desc(),
                nulls_last(Thread.last_msg_num.desc()),
                Thread.created_at.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()

    items: list[UnreadThreadItem] = []
    for row in rows:
        # Reuse the allocator's format helper so the response uses the
        # same zero-padding semantics as the rest of the system. A row is
        # here only because `unread_count > 0`, so the thread has msgs and
        # its activity key is set; the guard is for a key that has somehow
        # gone stale, where reporting msg-000 would be worse than nothing.
        latest_msg_id = (
            format_msg_id(row.latest_num) if row.latest_num is not None else ""
        )
        items.append(
            UnreadThreadItem(
                thread_id=row.thread_id,
                title=row.title,
                status=row.status,
                owner=row.owner,
                latest_msg_id=latest_msg_id,
                last_read_msg_id=row.last_read_msg_id,
                unread_count=row.unread_count,
            )
        )

    return UnreadListResponse(
        items=items, total=total, limit=limit, offset=offset,
    )
