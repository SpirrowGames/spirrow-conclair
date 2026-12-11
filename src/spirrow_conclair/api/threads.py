"""Thread endpoints (open / list / get).

POST /v1/projects/{project}/threads      — open_thread
GET  /v1/projects/{project}/threads      — list_threads
GET  /v1/projects/{project}/threads/{id} — get_thread (mode=full|summary,
                                           optional include_digest)
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, status
from sqlalchemy import ColumnElement, Select, func, nulls_last, select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.api.messages import post_message_in_session
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import ChatroomIntegrityError, ChatroomNotFoundError
from spirrow_conclair.models import ChatroomEvent, Message, Thread
from spirrow_conclair.schemas import (
    CloseThreadRequest,
    CloseThreadResponse,
    OpenThreadRequest,
    OpenThreadResponse,
    ThreadListResponse,
    ThreadStatus,
    ThreadView,
)
from spirrow_conclair.schemas import (
    Message as MessageSchema,
)
from spirrow_conclair.schemas import (
    Thread as ThreadSchema,
)
from spirrow_conclair.services import integrity as integrity_svc
from spirrow_conclair.services import read_cursor as read_cursor_svc
from spirrow_conclair.services.digest import fetch_digest_response
from spirrow_conclair.services.identity import ViaHttp, note_identity
from spirrow_conclair.services.msg_id_allocator import allocate_next_msg_id, parse_msg_id
from spirrow_conclair.services.permissions import assert_owner_can_close
from spirrow_conclair.services.thread_rollup import (
    EMPTY_ROLLUP,
    ThreadRollup,
    fetch_rollups,
    fetch_thread_rollup,
    msg_num_expr,
)

router = APIRouter(prefix="/v1/projects/{project}/threads", tags=["threads"])

ProjectPath = Annotated[str, Path(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, Path(min_length=1, max_length=200)]


_ROLLUP_FIELDS = ("last_msg_id", "msg_count", "last_activity_at")
# Everything else on the response schema is stored on the ORM row. Derived
# from the schema rather than hand-listed so a field added later is carried
# over without editing this file.
_STORED_FIELDS = tuple(f for f in ThreadSchema.model_fields if f not in _ROLLUP_FIELDS)


def _thread_schema(thread_orm: Thread, rollup: ThreadRollup) -> ThreadSchema:
    """ORM row + activity rollup -> the wire shape.

    The rollup fields are required on the schema, so this is the only
    way to build a `Thread` response: a route that computed no rollup
    cannot accidentally emit a plausible-looking `msg_count: 0`.
    """
    payload: dict[str, object] = {f: getattr(thread_orm, f) for f in _STORED_FIELDS}
    payload["last_msg_id"] = rollup.last_msg_id
    payload["msg_count"] = rollup.msg_count
    payload["last_activity_at"] = rollup.last_activity_at
    return ThreadSchema.model_validate(payload)


# --- POST /threads (open_thread) -----------------------------------------


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=OpenThreadResponse,
    summary="Open a new thread (creates the thread + its propose message in one txn)",
)
async def open_thread(
    project: ProjectPath,
    body: OpenThreadRequest,
    session: SessionDep,
    via_http: ViaHttp = False,
) -> OpenThreadResponse:
    if via_http:
        await note_identity(session, route="open_thread", identity=body.owner)
    return await open_thread_impl(project, body, session)


async def open_thread_impl(
    project: str,
    body: OpenThreadRequest,
    session: AsyncSession,
    *,
    authenticated_principal: str | None = None,
) -> OpenThreadResponse:
    """``open_thread`` with the principal the UDS app authenticated.

    The TCP route passes no principal, so its propose msg stores NULL; only
    ``principal_app`` passes one.
    """
    timestamp = body.timestamp or datetime.now(UTC)

    async with session.begin():
        # Reject if a thread with the same id already exists in this project.
        existing = await session.scalar(
            select(Thread.thread_id).where(
                Thread.project == project, Thread.thread_id == body.thread_id
            )
        )
        if existing:
            raise ChatroomIntegrityError(
                f"Thread '{body.thread_id}' already exists in project '{project}'",
                details={"project": project, "thread_id": body.thread_id},
            )

        # Invariant 7 is not asserted on this route, and that is not an
        # omission: it only has something to say about a msg that closes its
        # thread, and closes_thread is hardcoded None below -- a thread's
        # opening message cannot close it. Adding the call here would be a
        # branch that can never be taken. The DB CHECK still covers the row.
        msg_id = await allocate_next_msg_id(session, project)

        thread_orm = Thread(
            project=project,
            thread_id=body.thread_id,
            title=body.title,
            owner=body.owner,
            status="active",
            created_at=timestamp,
            created_by_msg=msg_id,
            resolved_by_msg=None,
            affects_threads=[],
            tags=list(body.tags),
            # The propose msg below is this thread's newest (and only) msg, so
            # the activity key is known without a query. The other write site
            # is post_message_in_session; those two are the whole write path.
            last_msg_num=parse_msg_id(msg_id),
        )
        msg_orm = Message(
            project=project,
            msg_id=msg_id,
            thread_id=body.thread_id,
            author=body.owner,
            timestamp=timestamp,
            commit_ref=body.commit_ref,
            type="propose",
            content=body.propose_content,
            reply_to=None,
            references_threads=[],
            related_tasks=[],
            closes_thread=None,
            tags=list(body.tags),
            embodiment=body.embodiment,
            role=body.role,
            next_participant=body.next_participant,
            authenticated_principal=authenticated_principal,
        )
        event_orm = ChatroomEvent(
            project=project,
            timestamp=timestamp,
            actor=body.owner,
            action="open_thread",
            thread_id=body.thread_id,
            msg_id=msg_id,
            details={},
        )
        # Composite FK (messages.project,thread_id -> threads) is not picked
        # up by SQLAlchemy's topological flush order, so flush the thread
        # first to satisfy the constraint.
        session.add(thread_orm)
        await session.flush()
        session.add(msg_orm)
        session.add(event_orm)
        # D-3: the owner has read the propose they just wrote, in the same
        # transaction (the thread row must exist first: the cursor FK).
        await read_cursor_svc.advance_after_post(
            session,
            project=project,
            thread_id=body.thread_id,
            author=body.owner,
            msg_id=msg_id,
        )

    # The propose is the thread's only msg by construction, so the rollup
    # is known exactly here -- no aggregate round-trip on the write path.
    return OpenThreadResponse(
        thread=_thread_schema(
            thread_orm,
            ThreadRollup(
                last_msg_id=msg_id, msg_count=1, last_activity_at=timestamp
            ),
        ),
        msg=MessageSchema.model_validate(msg_orm),
    )


# --- GET /threads (list_threads) -----------------------------------------


def listing_query(
    project: str,
    conditions: list[ColumnElement[bool]],
    *,
    limit: int,
    offset: int,
) -> Select[tuple[Thread]]:
    """The statement behind ``GET /threads``, as an object.

    Lifted out of the route so the scale suite
    (``tests/integration/test_thread_listing_scale.py``) can ``EXPLAIN``
    *this* statement rather than a hand-copied lookalike. A query whose
    cost is an argument in review has to be measurable without a
    transcription step that can go stale.
    """
    del project  # part of `conditions`; kept for a readable call site
    return (
        select(Thread)
        .where(*conditions)
        # Order on the msg *sequence* (`last_msg_num`), not on
        # `last_activity_at`. The two normally agree -- timestamps come
        # from the server -- but `timestamp` is a *request* field
        # (PostMessageRequest / OpenThreadRequest), so ordering on it
        # means a caller can decide where a thread lands. The two errors
        # are not symmetric: a backdated post would sink the thread it
        # was just posted to (a live thread hidden -- the exact failure
        # this listing exists to prevent), whereas the sequence can only
        # surface a backfilled thread too high, which the reader sees and
        # dismisses. `last_activity_at` stays on the response as the
        # human-readable rendering of the same fact.
        #
        # msg_id is allocated project-wide, so `last_msg_num` is unique
        # across the threads of one project -- the first key is by itself
        # a total order. The tiebreakers below only bind for rows where
        # it is NULL (a thread with no msgs, which open_thread makes
        # unreachable), so they are a guard rather than a load-bearing
        # rule.
        #
        # Cost: this reads `threads` only, and `idx_threads_activity`
        # matches the key exactly, so the LIMIT terminates the scan. The
        # earlier form -- ordering on a GROUP BY over `messages` -- could
        # not, and was measured at 85 ms / 133 ms where this is ~3 ms;
        # see `services/thread_rollup` for the table and the point at
        # which to re-measure.
        .order_by(
            nulls_last(Thread.last_msg_num.desc()),
            Thread.created_at.desc(),
            Thread.thread_id.asc(),
        )
        .limit(limit)
        .offset(offset)
    )


@router.get(
    "",
    response_model=ThreadListResponse,
    summary="List threads (activity-ordered) with optional status / owner filter",
)
async def list_threads(
    project: ProjectPath,
    session: SessionDep,
    status_filter: Annotated[
        list[ThreadStatus] | None,
        Query(alias="status", description="Filter by thread status (repeatable)"),
    ] = None,
    owner: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    # Self-declared reader (T-identity-required-and-auto-read-cursor, msg-061
    # D-2). Optional during the warn period: a missing or unregistered value
    # is counted in identity_warnings, never refused.
    identity_name: Annotated[str | None, Query(max_length=200)] = None,
    via_http: ViaHttp = False,
) -> ThreadListResponse:
    """List threads, newest activity first.

    Each item is a full `Thread`, which carries `last_msg_id` /
    `msg_count` / `last_activity_at` alongside `created_by_msg` (the
    *first* msg). Triage therefore does not require opening a thread to
    learn whether anything has happened in it.

    Ordering is by the thread's newest msg -- a thread opened in June
    and posted to today sorts above one opened in August and silent
    since. The key is the *server-allocated* msg sequence (max msg_id),
    not `last_activity_at`; see the ordering comment below. Ties break
    on `created_at DESC`, then `thread_id`.
    """
    if via_http:
        await note_identity(session, route="list_threads", identity=identity_name)
    conditions: list[ColumnElement[bool]] = [Thread.project == project]
    if status_filter:
        conditions.append(Thread.status.in_(status_filter))
    if owner:
        conditions.append(Thread.owner == owner)

    total = await session.scalar(
        select(func.count()).select_from(Thread).where(*conditions)
    ) or 0

    threads = (
        (await session.execute(listing_query(project, conditions, limit=limit, offset=offset)))
        .scalars()
        .all()
    )

    # The display half of the rollup, for the <=`limit` rows just selected.
    # Two round-trips instead of one join, deliberately: the join had to
    # aggregate every msg in the table before the LIMIT could apply, whereas
    # this aggregate is bounded by the page.
    rollups = await fetch_rollups(
        session, project=project, thread_ids=[t.thread_id for t in threads]
    )

    return ThreadListResponse(
        items=[
            _thread_schema(thread, rollups.get(thread.thread_id, EMPTY_ROLLUP))
            for thread in threads
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


# --- GET /threads/{thread_id} (get_thread) -------------------------------


@router.get(
    "/{thread_id}",
    response_model=ThreadView,
    summary="Get a thread with its messages (full or summary mode)",
)
async def get_thread(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    mode: Annotated[Literal["full", "summary"], Query()] = "full",
    # Orthogonal to `mode`, and deliberately a separate parameter rather
    # than a third `mode` value. `mode=summary` filters the *messages*
    # (decide-only on a resolved thread) and mindwire's read tools depend
    # on that meaning; the LLM digest is a different object under a
    # different name. Defaults off so no existing caller pays for a field
    # it does not read.
    include_digest: Annotated[bool, Query()] = False,
    # ``false`` returns the thread and (if asked) the digest without any msg
    # body, and so moves no read cursor: the "digest only" read
    # (T-identity-required-and-auto-read-cursor v1 §3, msg-062). Without it a
    # caller that drops the msgs it was sent would have them marked read.
    include_messages: Annotated[bool, Query()] = True,
    # Which stored digest to embed. Unpinned by default, which is what makes
    # "give me the summary" work without the caller knowing what styles a
    # producer happens to write; see `services.digest.fetch_digest_response`.
    digest_style: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    # Self-declared reader (T-identity-required-and-auto-read-cursor, msg-061
    # D-2). Optional during the warn period: a missing or unregistered value
    # is counted in identity_warnings, never refused.
    identity_name: Annotated[str | None, Query(max_length=200)] = None,
    via_http: ViaHttp = False,
) -> ThreadView:
    if via_http:
        await note_identity(session, route="get_thread", identity=identity_name)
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

    msg_query = (
        select(Message)
        .where(Message.project == project, Message.thread_id == thread_id)
        .order_by(msg_num_expr())
    )
    # `summary` view on a resolved thread returns the msg that actually
    # closed it. Active / awaiting_reply / superseded / parked threads
    # always show the full message list; the spec's "archive concept"
    # is realised purely through this filter.
    #
    # The filter is `msg_id == thread.resolved_by_msg`, not
    # `type == "decide"`. `messages` is append-only, so any decide row
    # written into a resolved thread before `assert_thread_writable`
    # shipped stays there forever -- filtering on type alone would
    # surface those alongside the real close, and the "summary is one
    # msg" affordance the tool docstring sells would silently break
    # (this is what T-conclair-accepts-decide-onto-resolved-thread
    # msg-348 caught). Filtering on the thread row's own record of which
    # decide closed it makes the summary return exactly one msg when the
    # schema is consistent, and zero when it is not (the
    # `inconsistent_resolved` audit finding -- already reported, and not
    # papered over here). Both are honest; a spurious-second-decide
    # result is not.
    summary_filtered = mode == "summary" and thread.status == "resolved"
    if summary_filtered:
        msg_query = msg_query.where(Message.msg_id == thread.resolved_by_msg)

    msg_rows = (
        (await session.execute(msg_query)).scalars().all() if include_messages else []
    )

    # Rollup comes from its own aggregate rather than from len(msg_rows):
    # `summary` mode filters the list down to the decide msg, so counting
    # the returned rows would under-report exactly where the list is
    # shortest.
    rollup = await fetch_thread_rollup(session, project=project, thread_id=thread_id)

    # The rollup already in hand is passed through, so `thread_last_msg_id`
    # in the digest block is the *same* value `thread.last_msg_id` reports
    # and the embed costs one indexed row lookup plus one bounded count --
    # no second aggregate. Embedding rather than making the caller do a
    # second request is the point: `behind_by` is a statement about the
    # messages this same response carries, and two requests would be two
    # statements about two moments (see thread_rollup's note on values
    # that are individually plausible and jointly false).
    digest = (
        await fetch_digest_response(
            session,
            project=project,
            thread_id=thread_id,
            style=digest_style,
            rollup=rollup,
        )
        if include_digest
        else None
    )

    view = ThreadView(
        thread=_thread_schema(thread, rollup),
        messages=[MessageSchema.model_validate(m) for m in msg_rows],
        mode=mode,
        digest=digest,
    )

    # D-3 (msg-061): the reader has read the msgs whose body this response
    # carries, and only up to the first msg after their cursor that it does
    # not carry (design v1 §3 / v2 §3). The target comes from `msg_rows`
    # alone, never from a fresh "latest", so a msg posted after the rows
    # were read stays unread. Nothing moves for a missing or unregistered
    # identity. Pinned by tests/integration/test_api_auto_read.py.
    if identity_name and msg_rows:
        await read_cursor_svc.advance_after_read(
            session,
            project=project,
            thread_id=thread_id,
            identity=identity_name,
            returned_msg_ids=[m.msg_id for m in msg_rows],
            complete=not summary_filtered,
        )
        await session.commit()

    return view


# --- POST /threads/{thread_id}/close (close_thread shortcut) -------------


@router.post(
    "/{thread_id}/close",
    status_code=status.HTTP_201_CREATED,
    response_model=CloseThreadResponse,
    summary="Close a thread by posting a decide msg (owner-only)",
)
async def close_thread(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: CloseThreadRequest,
    session: SessionDep,
    via_http: ViaHttp = False,
) -> CloseThreadResponse:
    if via_http:
        await note_identity(session, route="close_thread", identity=body.author)
    return await close_thread_impl(project, thread_id, body, session)


async def close_thread_impl(
    project: str,
    thread_id: str,
    body: CloseThreadRequest,
    session: AsyncSession,
    *,
    authenticated_principal: str | None = None,
) -> CloseThreadResponse:
    """``close_thread`` with the principal the UDS app authenticated."""
    async with session.begin():
        thread = await integrity_svc.fetch_thread_or_raise(
            session, project=project, thread_id=thread_id
        )
        # Two-layer ownership check, deliberately. This caller-level
        # ``assert_owner_can_close`` runs on the pre-lock, stale ``thread``
        # read from ``fetch_thread_or_raise`` and exists **for the 403 UX**:
        # a plain non-owner attempt should surface as a permission error,
        # not the ``ChatroomIntegrityError`` (409) that would otherwise come
        # back from ``assert_closes_thread_rule`` under the lock.
        #
        # The **load-bearing** ownership check is
        # ``assert_closes_thread_rule`` inside ``post_message_in_session``,
        # which runs *after* ``session.refresh(thread, with_for_update=True)``
        # on the freshly locked row. A stale caller-level pass followed by a
        # concurrent ``thread.owner`` mutation is therefore rejected by the
        # under-lock check with 409 -- see
        # ``test_owner_change_between_caller_check_and_refresh_is_rejected``
        # for the TOCTOU pin (``tests/integration/test_api_double_close_race.py``).
        # Owner has no API-surface mutation today (grep: written only in
        # ``open_thread``), so the two-layer check is defense-in-depth
        # against a future feature; the correctness of *this* PR does not
        # depend on such a feature existing.
        #
        # ADR-2026-06-04-19 D-5: ``owner_override`` (human Tier-C force-close,
        # gated by Magickit) skips the ownership clause only.
        assert_owner_can_close(thread, body.author, owner_override=body.owner_override)

        msg_orm, _transition = await post_message_in_session(
            session,
            project=project,
            thread=thread,
            msg_type="decide",
            author=body.author,
            content=body.summary_content,
            references_threads=None,
            related_tasks=body.related_tasks,
            closes_thread=thread_id,
            tags=body.tags,
            commit_ref=body.commit_ref,
            timestamp=body.timestamp,
            embodiment=body.embodiment,
            role=body.role,
            # This route always sets closes_thread, so invariant 7 makes NULL
            # the only value it can carry. Passed through rather than dropped
            # on purpose: a caller who supplies one has misunderstood what
            # closing means, and should be told (409) instead of having the
            # field silently discarded.
            next_participant=body.next_participant,
            owner_override=body.owner_override,
            owner_override_reason=body.owner_override_reason,
            close_sanction=body.close_sanction,
            authenticated_principal=authenticated_principal,
        )
        # affects_threads is a thread-level field patched *after*
        # post_message_in_session, not before. The row-lock refresh inside
        # that call reloads every column from the DB, so a pre-call
        # assignment would be silently discarded (SQLAlchemy's refresh
        # overwrites pending attribute changes on the reloaded instance).
        # Assigning after the refresh keeps the change in the same txn --
        # the outer ``session.begin()`` flushes it on commit alongside the
        # msg row and status transition -- and preserves the semantics the
        # ``test_owner_can_close`` assertion pins.
        #
        # Unconditional assignment, deliberately. ``body.affects_threads``
        # is ``list[str] = Field(default_factory=list)`` on the schema
        # (see ``CloseThreadRequest``), so Pydantic makes it always a
        # list -- never ``None`` -- and an omitted field is
        # indistinguishable from an explicit ``[]``. The previous ``if
        # body.affects_threads:`` guard therefore only *looked* like it
        # preserved an old non-empty value on an empty request; there is
        # no reachable state where that matters. ``open_thread``
        # initialises the column to ``[]`` and this is the only route
        # that writes it, so a caller who sends ``[]`` is either
        # explicitly clearing (from ``[]`` to ``[]`` -- no-op) or leaving
        # it alone (still ``[]``). The unconditional form removes a
        # false-optimisation conditional that implied a nullable schema
        # this repo does not have. A future ``list[str] | None`` schema
        # that carried "no change" semantics would need an ``is not
        # None`` gate here **and** a schema change; today, neither
        # exists.
        thread.affects_threads = list(body.affects_threads)
        # Inside the txn, after post_message_in_session flushed the decide
        # msg -- so the count includes the msg this call just wrote.
        rollup = await fetch_thread_rollup(
            session, project=project, thread_id=thread_id
        )

    return CloseThreadResponse(
        thread=_thread_schema(thread, rollup),
        decide_msg=MessageSchema.model_validate(msg_orm),
    )
