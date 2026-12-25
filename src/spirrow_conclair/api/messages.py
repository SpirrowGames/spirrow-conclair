"""Message endpoints (post)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import (
    ChatroomDBError,
    ChatroomIdempotencyKeyReusedError,
)
from spirrow_conclair.models import (
    ChatroomEvent,
    Message,
    MessageIdempotencyKey,
    Thread,
)
from spirrow_conclair.schemas import (
    CloseSanction,
    PostMessageRequest,
    PostMessageResponse,
    ReplayCheckAbsentResponse,
    ReplayCheckMatch,
    ReplayCheckMatchResponse,
    ReplayCheckRequest,
)
from spirrow_conclair.schemas import (
    Message as MessageSchema,
)
from spirrow_conclair.services import idempotency as idempotency_svc
from spirrow_conclair.services import integrity as integrity_svc
from spirrow_conclair.services.close_sanction import (
    CLOSE_SANCTION_KEY,
    UNSPECIFIED_SANCTION,
)
from spirrow_conclair.services import read_cursor as read_cursor_svc
from spirrow_conclair.services import relay_open as relay_open_svc
from spirrow_conclair.services.identity import ViaHttp, note_identity
from spirrow_conclair.services.msg_id_allocator import allocate_next_msg_id, parse_msg_id
from spirrow_conclair.services.status_transition import compute_transition

router = APIRouter(
    prefix="/v1/projects/{project}/threads/{thread_id}/messages",
    tags=["messages"],
)

ProjectPath = Annotated[str, Path(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, Path(min_length=1, max_length=200)]


async def lock_thread(session: AsyncSession, thread: Thread) -> None:
    """Take ``thread``'s row lock and reload its attributes in the same read.

    Contract (T-conclair-relay-principal-surface v2, msg-029 Obj-1-1):

    - After this returns, every attribute of ``thread`` holds the value
      committed at the moment the lock was granted -- the read that takes the
      lock is the read that reloads them.
    - A caller must not decide anything from an attribute it read *before*
      calling this. Loading the row first (``fetch_thread_or_raise``) is for
      existence only.

    The two callers are ``post_message_in_session`` and the relay route
    (``api.relay``). Both live behind this one function, so
    ``with_for_update`` still has exactly one call site in the tree
    (``tests/unit/test_row_lock_is_at_the_choke_point.py``).

    Why a reload and not a second ``select``, and the lock order:

    This is the reason the assert/transition block in
    ``post_message_in_session`` can read `thread.status` and trust it.
    ``SELECT ... FOR UPDATE`` on the thread row serialises every writer
    against the same thread until this transaction commits: whichever
    request wins the lock reads the newest committed state, does the
    read-modify-write, and releases; the next request then sees the
    committed result and is refused (or accepted) by the existing
    ``compute_transition`` / ``assert_closes_thread_rule`` rules with
    no new error type introduced.

    ``session.refresh(..., with_for_update=True)``, not a bare
    ``SELECT FOR UPDATE``, because the caller has already loaded this
    ORM instance (``fetch_thread_or_raise``). A second ``select()``
    would take the row lock but hand back the identity-map instance
    with its stale attributes still in place -- ``populate_existing``
    off, no attribute merge -- so the lock would be held while
    ``thread.status`` remained the pre-race value the race exists to
    invalidate. ``refresh`` reloads the attributes as part of the
    locking read; that reload is what makes the lock load-bearing.

    The single choke point matters. ``post_message_in_session`` is the
    only path that writes a msg to an existing thread (open_thread
    constructs a fresh row and has no competitor), so one line here
    covers every write route; a per-caller ``FOR UPDATE`` on the outer
    ``fetch_thread_or_raise`` would still be correct today but would
    lose the guarantee the first time a new caller forgot to add it.
    ``git grep with_for_update`` returning exactly one hit is how a
    reviewer can see that guarantee has not drifted.

    Lock order across the transaction is row(thread) -> advisory
    (project) -- consistent for every writer (the allocator takes the
    advisory lock; nothing takes them in the reverse order), so this
    cannot deadlock. A caller that locks two threads (the relay route
    locks origin and target) takes the two rows in ascending
    ``thread_id`` order before any advisory lock, so two relays in
    opposite directions also queue rather than deadlock.

    READ COMMITTED is assumed; on REPEATABLE READ or SERIALIZABLE the
    refresh would either read the same snapshot
    (defeating the fix) or raise a 40001 serialization failure at
    lock time, and this design would need to be revisited.
    """
    await session.refresh(thread, with_for_update=True)


async def post_message_in_session(
    session: AsyncSession,
    *,
    project: str,
    thread: Thread,
    msg_type: str,
    author: str,
    content: str,
    reply_to: str | None = None,
    references_threads: list[str] | None = None,
    related_tasks: list[str] | None = None,
    closes_thread: str | None = None,
    tags: list[str] | None = None,
    commit_ref: str | None = None,
    timestamp: datetime | None = None,
    embodiment: str | None = None,
    role: str | None = None,
    next_participant: str | None = None,
    disposition: dict[str, Any] | None = None,
    tier_c: dict[str, Any] | None = None,
    owner_override: bool = False,
    owner_override_reason: str | None = None,
    close_sanction: CloseSanction | None = None,
    idempotency: idempotency_svc.IdempotencyClaim | None = None,
    authenticated_principal: str | None = None,
    relay_origin: dict[str, Any] | None = None,
    read_advance: Literal["auto", "none"] = "auto",
) -> tuple[Message, str | None]:
    """Insert a single message + status-transition event (if any).

    MUST be called inside an active transaction. Returns the new Message
    and the new thread.status if a transition occurred (else None). The
    `thread` arg is updated in-place to reflect the post-transition state.

    ADR-2026-06-04-19 D-5: ``owner_override`` relaxes only the ownership
    clause of the closes_thread rule. When it actually takes effect (the
    author is not the owner), the post_message audit event records the
    bypass (``owner_override`` / ``thread_owner`` / ``owner_override_reason``)
    so "who force-closed whose thread, and why" is traceable.

    **This function is the sanction recorder**, and that placement is the
    property the audit's strictest bucket rests on. Both routes that can write
    a ``closes_thread`` msg funnel through here (``POST .../messages`` and
    ``POST .../close``; ``open_thread`` hardcodes ``closes_thread=None``), so
    "no record" can mean "did not come through the write path". Putting the
    recorder in the callers instead would make one forgotten call site
    indistinguishable from a direct INSERT -- see ``services.close_sanction``.

    ``idempotency`` (optional): a keyed post. Looked up right after the row
    lock and *before* ``assert_thread_writable``: the retry that matters most
    is a close whose response was lost, and by then the thread is resolved.
    A stored row whose ``request_hash`` and ``body_hash`` both match answers
    the call with the stored msg (``idempotency.replayed = True``, transition
    ``None``) and writes nothing; any other stored row is a 409. With no row,
    the explicit request (if any) is cross-checked against the post, the post
    goes through every check as usual, and the key row is written in this
    transaction. See ``services.idempotency``. Pinned by
    ``tests/integration/test_api_idempotency.py::test_close_retry_on_resolved_thread_is_replayed_and_writes_nothing``
    and ``::test_concurrent_same_key_one_writes_one_replays``.

    ``authenticated_principal`` / ``relay_origin`` are keyword-only and
    default to None. Only the UDS principal app (``principal_app``) passes a
    non-None value; the TCP routes never do, and their request models refuse
    both keys (``schemas.message.refuse_principal_fields``). Contract for a
    future importer: it must write both as NULL and ship a test that checks
    it. That is a rule stated here, not something this function enforces.

    ``read_advance`` (keyword-only, default ``"auto"``): ``"none"`` skips the
    author's cursor advance below. Only the post route passes it; close and
    relay keep the default. Pinned by ``tests/integration/
    test_api_read_advance.py::test_post_with_none_leaves_the_author_cursor``.
    """
    references_threads = list(references_threads or [])
    related_tasks = list(related_tasks or [])
    tags = list(tags or [])
    timestamp = timestamp or datetime.now(UTC)

    # The one place a per-thread row lock is taken -- see ``lock_thread``
    # for why it is a reload and why it lives at this single call path.
    await lock_thread(session, thread)

    # Keyed retries are answered here, under the row lock (so two posts with
    # one key queue, and the second sees the first's committed row) and in
    # front of `assert_thread_writable` (so a retried close of a now-resolved
    # thread is replayed rather than refused). A replay re-proves no state;
    # the first post's acceptance stands for it.
    if idempotency is not None:
        stored_key = await idempotency_svc.find_key(
            session, project=project, thread_id=thread.thread_id, key=idempotency.key
        )
        if stored_key is not None:
            if (
                stored_key.request_hash == idempotency.request_hash
                and stored_key.body_hash == idempotency.body_hash
            ):
                stored_msg = await session.get(Message, (project, stored_key.msg_id))
                if stored_msg is None:  # the msg FK is meant to rule this out
                    raise ChatroomDBError(
                        f"idempotency key {idempotency.key!r} names missing {stored_key.msg_id}"
                    )
                idempotency.replayed = True
                return stored_msg, None
            raise ChatroomIdempotencyKeyReusedError(
                f"idempotency_key {idempotency.key!r} already names a different "
                f"post in thread {thread.thread_id}",
                details={"idempotency_key": idempotency.key},
            )
        if idempotency.explicit_request is not None:
            idempotency_svc.check_request_matches_body(
                idempotency.explicit_request,
                author=author,
                msg_type=msg_type,
                closes_thread=closes_thread,
                next_participant=next_participant,
                content=content,
                disposition=disposition,
            )

    # Refuse writes into a resolved thread. Runs immediately after the
    # refresh -- and only after -- so `thread.status` reflects the newest
    # committed state and a concurrent close cannot slip past this check
    # (msg-405 TOCTOU). Kept in front of every other assert because those
    # touch the DB (`assert_propose_invariant`, `assert_reply_to_in_thread`,
    # `assert_references_threads_exist`) and this one answers a question
    # they should not even be asked when the thread is terminal.
    integrity_svc.assert_thread_writable(thread)
    # A relay-opened thread never hands to Fermi, on any write path
    # (T-chatroom-relay-open-thread v2 Obj-1-3). Here, after the refresh,
    # because this is the one function every write into an existing thread
    # goes through.
    await relay_open_svc.assert_no_forbidden_handoff(
        session, thread=thread, next_participant=next_participant, content=content
    )

    # Pre-write asserts (each raises ChatroomIntegrityError on violation).
    await integrity_svc.assert_propose_invariant(
        session,
        project=project,
        thread=thread,
        msg_type=msg_type,
        author=author,
    )
    # owner_override only meaningfully bypasses when the author isn't the
    # owner; capture that so the audit reflects an *actual* force-close.
    owner_override_applied = bool(owner_override) and author != thread.owner
    integrity_svc.assert_closes_thread_rule(
        thread=thread,
        msg_type=msg_type,
        closes_thread=closes_thread,
        author=author,
        owner_override=owner_override,
    )
    # Order matters: this one accepts any non-None closes_thread as proof the
    # msg closes its thread, which the assert above is what makes true (right
    # thread, right author, type='decide'). See assert_next_participant_rule.
    integrity_svc.assert_next_participant_rule(
        next_participant=next_participant,
        closes_thread=closes_thread,
    )
    # Same placement rule as the one above: after assert_closes_thread_rule.
    integrity_svc.assert_disposition_close_rule(
        disposition=disposition,
        closes_thread=closes_thread,
    )
    await integrity_svc.assert_reply_to_in_thread(
        session,
        project=project,
        thread_id=thread.thread_id,
        reply_to=reply_to,
    )
    await integrity_svc.assert_references_threads_exist(
        session,
        project=project,
        references_threads=references_threads,
    )
    # A `naysayer_approved` or `settled_disposition` sanction's evidence is a
    # msg in this thread, so it is checked here, at the one choke point both
    # close routes share. `thread` is the row locked above, which is what
    # makes the settled_disposition head comparison a compare-and-set: this
    # call must stay after the refresh and before `allocate_next_msg_id`.
    await integrity_svc.assert_close_sanction_evidence(
        session,
        project=project,
        thread=thread,
        close_sanction=close_sanction,
    )

    msg_id = await allocate_next_msg_id(session, project)
    msg_orm = Message(
        project=project,
        msg_id=msg_id,
        thread_id=thread.thread_id,
        author=author,
        timestamp=timestamp,
        commit_ref=commit_ref,
        type=msg_type,
        content=content,
        reply_to=reply_to,
        references_threads=references_threads,
        related_tasks=related_tasks,
        closes_thread=closes_thread,
        tags=tags,
        embodiment=embodiment,
        role=role,
        next_participant=next_participant,
        disposition=disposition,
        tier_c=tier_c,
        authenticated_principal=authenticated_principal,
        relay_origin=relay_origin,
    )
    session.add(msg_orm)
    # The thread's activity sort key. This is the *only* place a msg is added
    # to an existing thread, and open_thread is the only other place a msg is
    # created at all, so those two assignments are the whole write path for
    # `threads.last_msg_num`. It is monotonic by construction (the allocator
    # hands out increasing numbers within a project), and the
    # `stale_activity_key` integrity check recomputes it from `messages`.
    thread.last_msg_num = parse_msg_id(msg_id)
    # Make the new msg visible to the status-transition event row insert
    # in the same transaction.
    await session.flush()

    # Same transaction as the msg: a key row never outlives a rolled-back
    # post, and the PK on (project, thread_id, key) is the last line behind
    # the lookup above.
    if idempotency is not None:
        session.add(
            MessageIdempotencyKey(
                project=project,
                thread_id=thread.thread_id,
                idempotency_key=idempotency.key,
                msg_id=msg_id,
                request_hash=idempotency.request_hash,
                body_hash=idempotency.body_hash,
                created_at=datetime.now(UTC),
            )
        )

    # status transition (raises ChatroomStateError on closed-thread decide)
    new_status, extra_fields = compute_transition(thread, msg_orm)

    transition_to: str | None = None
    if new_status is not None:
        prev_status = thread.status
        thread.status = new_status
        for field, value in extra_fields.items():
            setattr(thread, field, value)
        transition_to = new_status
        session.add(
            ChatroomEvent(
                project=project,
                timestamp=timestamp,
                actor=author,
                action="status_transition",
                thread_id=thread.thread_id,
                msg_id=msg_id,
                details={"from": prev_status, "to": new_status},
            )
        )

    post_details: dict[str, Any] = {"type": msg_type}
    if owner_override_applied:
        post_details["owner_override"] = True
        post_details["thread_owner"] = thread.owner
        post_details["owner_override_reason"] = owner_override_reason
    # The predicate here is deliberately the *audit's* predicate, spelled the
    # same way: `audit_project` walks msgs with `closes_thread` set whose
    # author is not the owner, and every such msg written from here carries a
    # record. Deriving it from `owner_override` instead would drift the two
    # apart the moment another clause learns to relax ownership.
    if closes_thread is not None and author != thread.owner:
        post_details[CLOSE_SANCTION_KEY] = (
            close_sanction.model_dump(exclude_none=True)
            if close_sanction is not None
            # A bare `owner_override` says a bypass applied and nothing about
            # which one. Recorded as exactly that rather than inferred from
            # the presence of `owner_override_reason`: a carve-out caller is
            # free to pass a reason too, so that proxy would launder a guess
            # into the audit trail.
            else dict(UNSPECIFIED_SANCTION)
        )
    session.add(
        ChatroomEvent(
            project=project,
            timestamp=timestamp,
            actor=author,
            action="post_message",
            thread_id=thread.thread_id,
            msg_id=msg_id,
            details=post_details,
        )
    )
    # D-3 (msg-061): the author has read up to their own msg. Same
    # transaction as the msg, and on every route that writes through here
    # (post, close, relay); a replayed keyed post returned above and writes
    # nothing, cursor included. Unregistered authors get no cursor row.
    # Pinned by tests/integration/test_api_auto_read.py::
    # test_post_advances_the_author_in_the_same_transaction.
    # `read_advance="none"` (post route only) leaves the cursor alone; the
    # caller sends a ranged mark_read for what the author was actually shown.
    if read_advance == "auto":
        await read_cursor_svc.advance_after_post(
            session,
            project=project,
            thread_id=thread.thread_id,
            author=author,
            msg_id=msg_id,
        )

    return msg_orm, transition_to


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=PostMessageResponse,
    summary="Post a message in an existing thread (status transitions applied automatically)",
)
async def post_message(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: PostMessageRequest,
    session: SessionDep,
    via_http: ViaHttp = False,
) -> PostMessageResponse:
    if via_http:
        await note_identity(session, route="post_message", identity=body.author)
    return await post_message_impl(project, thread_id, body, session)


async def post_message_impl(
    project: str,
    thread_id: str,
    body: PostMessageRequest,
    session: AsyncSession,
    *,
    authenticated_principal: str | None = None,
) -> PostMessageResponse:
    """``post_message`` with the principal the UDS app authenticated."""
    claim = idempotency_svc.build_claim(body)
    async with session.begin():
        thread = await integrity_svc.fetch_thread_or_raise(
            session, project=project, thread_id=thread_id
        )
        msg_orm, transition_to = await post_message_in_session(
            session,
            project=project,
            thread=thread,
            msg_type=body.type,
            author=body.author,
            content=body.content,
            reply_to=body.reply_to,
            references_threads=body.references_threads,
            related_tasks=body.related_tasks,
            closes_thread=body.closes_thread,
            tags=body.tags,
            commit_ref=body.commit_ref,
            timestamp=body.timestamp,
            embodiment=body.embodiment,
            role=body.role,
            next_participant=body.next_participant,
            # Stored as the validated model's JSON form: `fallback` is dropped
            # when absent rather than persisted as null, so the stored value
            # is exactly what a reader needs and nothing a reader must skip.
            disposition=(
                body.disposition.model_dump(mode="json", exclude_none=True)
                if body.disposition is not None
                else None
            ),
            # Verbatim: no model, no re-dump (Magickit validates it, D-3).
            tier_c=body.tier_c,
            owner_override=body.owner_override,
            owner_override_reason=body.owner_override_reason,
            close_sanction=body.close_sanction,
            idempotency=claim,
            authenticated_principal=authenticated_principal,
            read_advance=body.read_advance,
        )

    return PostMessageResponse(
        msg=MessageSchema.model_validate(msg_orm),
        thread_status_changed_to=transition_to,
        replayed=claim is not None and claim.replayed,
    )


@router.post(
    "/replay-check",
    response_model=ReplayCheckMatchResponse | ReplayCheckAbsentResponse,
    summary="Read-only: has a post with this idempotency key and request been written?",
)
async def replay_check(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: ReplayCheckRequest,
    session: SessionDep,
) -> ReplayCheckMatchResponse | ReplayCheckAbsentResponse:
    """Contract 3: compare ``request_hash`` only; write nothing.

    ``{"match": {...}}`` with the five values a replay's authority check
    needs, ``{"absent": true}``, or 409 ``IdempotencyKeyReused`` when the key
    names a post made from a different request. The body is hashed as sent;
    a direct caller passes its body minus ``idempotency_key`` /
    ``idempotency_request`` / ``timestamp``. Writing nothing is pinned by
    ``tests/integration/test_api_idempotency.py::test_replay_check_writes_nothing``.
    A request that cannot be hashed (an unpaired surrogate) is a 422 whether
    or not the key is stored:
    ``tests/integration/test_api_idempotency.py::test_replay_check_unpaired_surrogate_is_422``.
    """
    idempotency_svc.assert_utf8_encodable(body.idempotency_request)
    async with session.begin():
        thread = await integrity_svc.fetch_thread_or_raise(
            session, project=project, thread_id=thread_id
        )
        stored_key = await idempotency_svc.find_key(
            session,
            project=project,
            thread_id=thread.thread_id,
            key=body.idempotency_key,
        )
        if stored_key is None:
            return ReplayCheckAbsentResponse()
        if stored_key.request_hash != idempotency_svc.canonical_hash(body.idempotency_request):
            raise ChatroomIdempotencyKeyReusedError(
                f"idempotency_key {body.idempotency_key!r} already names a post "
                f"made from a different request in thread {thread.thread_id}",
                details={"idempotency_key": body.idempotency_key},
            )
        stored_msg = await session.get(Message, (project, stored_key.msg_id))
        post_event = (
            await session.execute(
                select(ChatroomEvent)
                .where(
                    ChatroomEvent.project == project,
                    ChatroomEvent.msg_id == stored_key.msg_id,
                    ChatroomEvent.action == "post_message",
                )
                .order_by(ChatroomEvent.id)
                .limit(1)
            )
        ).scalar_one_or_none()
        # Both are written in the key row's own transaction, so a miss here
        # is a damaged store; failing loudly beats reporting `false`/`null`
        # values nobody recorded.
        if stored_msg is None or post_event is None:
            raise ChatroomDBError(
                f"idempotency key {body.idempotency_key!r}: msg or post_message "
                f"event for {stored_key.msg_id} is missing"
            )
        details = post_event.details or {}
        sanction = details.get(CLOSE_SANCTION_KEY)
        sanction_kind: str | None = None
        if sanction is not None:
            kind = sanction.get("kind") if isinstance(sanction, dict) else None
            if not isinstance(kind, str):
                raise ChatroomDBError(
                    f"close sanction recorded for {stored_key.msg_id} has no kind"
                )
            sanction_kind = kind
        return ReplayCheckMatchResponse(
            match=ReplayCheckMatch(
                msg_id=stored_msg.msg_id,
                author=stored_msg.author,
                closes_thread=stored_msg.closes_thread,
                owner_override=details.get("owner_override") is True,
                close_sanction_kind=sanction_kind,
            )
        )
