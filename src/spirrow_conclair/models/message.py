"""Message ORM."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base

MESSAGE_TYPES = (
    "propose",
    "question",
    "answer",
    "decide",
    "report",
    "handoff",
    "ack",
)


class Message(Base):
    __tablename__ = "messages"

    project: Mapped[str] = mapped_column(Text, nullable=False)
    msg_id: Mapped[str] = mapped_column(Text, nullable=False)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(Text, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    commit_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    reply_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    references_threads: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    related_tasks: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    closes_thread: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default="[]")
    # ADR-2026-05-29-12: self-declared runtime form of the authoring agent.
    # Nullable for backward compatibility with pre-ADR-12 messages; on
    # state-transitioning types ({handoff, ack, decide}) Magickit enforces
    # mandatory declaration with a human-identity exemption.
    embodiment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ADR-2026-05-27-09 / msg-002 §2: per-msg role the author was acting under.
    # Conclair persists only; role × allowed_roles validation is enforced at
    # the Magickit orchestration layer against the Prismind identity record
    # (Conclair must not pull identity state cross-service).
    role: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who acts next, as a field rather than as prose in ``content``. Nullable:
    # omitting it is the pre-existing behaviour and stays unvalidated, so every
    # message written before this column existed remains legal.
    #
    # Conclair ascribes meaning to **no value here** -- it stores the string it
    # was given. Deciding whether "Heisenberg" may act requires the Prismind
    # identity record, and Conclair must not pull identity state cross-service
    # (same boundary as ``role`` above). The one thing it does enforce is
    # structural and needs nothing outside the row: see
    # ``messages_next_participant_close_check``.
    next_participant: Mapped[str | None] = mapped_column(Text, nullable=True)
    # How the author left the thread: ``{kind: done}`` or ``{kind:
    # blocked_on, trigger: {arm, ref}, wake, fallback?}``. Nullable for the
    # same reason as ``next_participant``: omitted is the pre-existing
    # behaviour, and every row written before migration 0010 is NULL.
    # Conclair checks shape only; whether ``wake`` resolves to an identity is
    # Magickit's question (same D-3 boundary as ``role``).
    #
    # ``none_as_null=True`` is load-bearing: SQLAlchemy's JSON types store a
    # Python ``None`` as the JSON value ``null`` by default, which is NOT SQL
    # NULL. Every msg posted without a disposition would then fail
    # ``disposition IS NULL`` in both CHECKs below, and the NULL-safe
    # predicates refuse a JSON ``null`` (it has no ``kind``).
    disposition: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Who authenticated this write (``google:<email>`` / ``tailnet:<node>``),
    # recorded only by the UDS principal app (``principal_app``); NULL for
    # every TCP write and every row before migration 0013. Never compared
    # with ``author`` (ADR-2026-05-27-09 D-4) -- the two answer different
    # questions. Immutable once set, and a NULL here cannot be filled in
    # later (trigger ``messages_principal_immutable``, migration 0013).
    authenticated_principal: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Server-built provenance of a relayed msg: ``{kind, project, thread_id,
    # head_msg_id, persona}``. Set only by the relay route; a client cannot
    # send it on any surface. ``none_as_null`` for the same reason as
    # ``disposition``: a Python None must be SQL NULL or the CHECKs below
    # and the partial UNIQUE index would see a JSON ``null``.
    relay_origin: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # The post's structured Tier-C declaration (``{v, labels, ask,
    # security_basis}``, spirrow-mindwire T-tierc-declaration-structured-field
    # v6). Stored verbatim and returned verbatim: what the value may contain
    # is Magickit's check (D-3); the only rule here is the object-shape CHECK
    # below. NULL when the caller sent none, which includes every row before
    # migration 0020. ``none_as_null`` for the same reason as ``disposition``.
    tier_c: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )

    __table_args__ = (
        PrimaryKeyConstraint("project", "msg_id", name="messages_pkey"),
        ForeignKeyConstraint(
            ["project", "thread_id"],
            ["threads.project", "threads.thread_id"],
            name="messages_thread_fkey",
        ),
        CheckConstraint(
            f"type IN {MESSAGE_TYPES}",
            name="messages_type_check",
        ),
        # A msg that closes its thread names no successor. "Nobody is next" and
        # "this thread is finished" are the same fact, and the thread is its
        # keeper (``closes_thread`` -> ``resolved`` / ``resolved_by_msg``), so
        # the message layer states it once -- by closing -- and never again.
        #
        # What this forbids is a *settled thread with a pending successor*: a
        # row that simultaneously says the work is over and that somebody still
        # owes a turn. Nothing downstream can act on that, and ``messages`` is
        # append-only, so it could not be repaired afterwards.
        #
        # Note what is deliberately NOT here: a sentinel meaning "no successor".
        # An earlier draft reserved the string 'none' for that and required it
        # to accompany a close -- but once tied, it could say nothing the
        # adjacent ``closes_thread`` did not already say, so it was a second
        # encoding of one fact, which is the very thing this constraint exists
        # to prevent. There is now exactly one way to record that a thread has
        # no successor: close it. (Tier B naysayer on PR #13.)
        #
        # Duplicated deliberately in ``services.integrity`` as a pre-write
        # assert. That one produces the 409 a caller can act on; this one makes
        # the state unrepresentable if a future write path forgets to ask.
        CheckConstraint(
            "closes_thread IS NULL OR next_participant IS NULL",
            name="messages_next_participant_close_check",
        ),
        # Shape floor for ``disposition``. The full shape (trigger / wake /
        # fallback, extra keys refused) is the pydantic model's; this is the
        # part a writer that bypasses the API cannot get wrong either.
        #
        # NULL-safe on purpose. A CHECK passes when its expression is NULL,
        # and ``->>'kind'`` is NULL for ``{}`` and for any non-object (an
        # array, a scalar), so the bare ``IN`` let those through. The
        # ``jsonb_typeof`` guard and the COALESCE make every such value
        # evaluate to FALSE. (PR-gate on #32.)
        CheckConstraint(
            "disposition IS NULL OR (jsonb_typeof(disposition) = 'object' "
            "AND COALESCE(disposition->>'kind', '') IN ('done', 'blocked_on'))",
            name="messages_disposition_shape_check",
        ),
        # Same reasoning as the next_participant check above: a row that
        # closes its thread and still says somebody must be woken is a settled
        # thread with a pending successor. A closing row may say ``done`` or
        # nothing. Mirrored by ``services.integrity.assert_disposition_close_rule``
        # (409 for the caller); this makes the state unrepresentable.
        CheckConstraint(
            # COALESCE for the same reason as the shape check: without it a
            # closing row carrying ``{}`` evaluated to NULL and passed.
            "closes_thread IS NULL OR disposition IS NULL "
            "OR COALESCE(disposition->>'kind', '') = 'done'",
            name="messages_disposition_close_check",
        ),
        # Migration 0020. Shape floor for ``tier_c``: an object or nothing.
        # Mirror of the literal SQL there.
        CheckConstraint(
            "tier_c IS NULL OR jsonb_typeof(tier_c) = 'object'",
            name="messages_tier_c_shape_check",
        ),
        # Migrations 0013 / 0021. A relay row names its principal unless it
        # is a relay post (ruling msg-365); ``IS TRUE`` keeps a missing or
        # JSON-null kind from evaluating to NULL. Its provenance is an
        # object. Mirrors of the literal SQL there.
        CheckConstraint(
            "relay_origin IS NULL "
            "OR (relay_origin->>'kind' = 'post') IS TRUE "
            "OR authenticated_principal IS NOT NULL",
            name="messages_relay_origin_principal_check",
        ),
        CheckConstraint(
            "relay_origin IS NULL OR jsonb_typeof(relay_origin) = 'object'",
            name="messages_relay_origin_shape_check",
        ),
        # Migration 0021: a relay post names its origin project, which is
        # part of the unique key below (NULL would be distinct there).
        CheckConstraint(
            "relay_origin IS NULL "
            "OR (relay_origin->>'kind' = 'post') IS NOT TRUE "
            "OR relay_origin->>'project' IS NOT NULL",
            name="messages_relay_post_project_check",
        ),
        # One relay per (origin project, origin thread, head, target
        # project, target thread). ``project`` is the row's -- the target's
        # -- project; the origin's is ``relay_origin->>'project'`` (0021,
        # X-3). The relay route maps a collision to 409 ``RelayDuplicate``.
        Index(
            "uq_messages_relay_post",
            "project",
            text("(relay_origin->>'project')"),
            text("(relay_origin->>'thread_id')"),
            text("(relay_origin->>'head_msg_id')"),
            "thread_id",
            unique=True,
            postgresql_where=text("relay_origin->>'kind' = 'post'"),
        ),
        # Migration 0019. A stage-2 open request (keyed by its origin and
        # request msg-id) is approved or rejected at most once: both
        # decisions share this index (T-chatroom-relay-open-thread v2
        # Obj-1-1 / Obj-1-2). Mirror of the literal SQL there.
        Index(
            "uq_messages_relay_open_decision",
            text("(relay_origin->>'origin_project')"),
            text("(relay_origin->>'origin_thread')"),
            text("(relay_origin->>'request_msg_id')"),
            unique=True,
            postgresql_where=text(
                "relay_origin->>'kind' IN ('approved-open', 'open-rejected')"
            ),
        ),
        Index("idx_messages_thread", "project", "thread_id"),
        # Covers the inbox's per-thread unread count (`GET /unread`): the
        # count's whole predicate -- project, thread, msg number past the
        # cursor -- is answerable from the index, so it is an index-only
        # scan rather than a heap fetch per msg. The expression must stay
        # identical to `services.thread_rollup.msg_num_expr` or the planner
        # will not use it. `INCLUDE (msg_id)` is what makes it index-only:
        # the planner counts a query as covered only when every *column* it
        # reads is in the index, and an expression over `msg_id` does not
        # put `msg_id` there (measured on #31: without it, a plain index
        # scan). Migration 0009 says why it exists.
        Index(
            "idx_messages_thread_num",
            "project",
            "thread_id",
            text("(CAST(SUBSTRING(msg_id FROM 5) AS BIGINT))"),
            postgresql_include=["msg_id"],
        ),
        Index("idx_messages_type", "project", "type"),
    )
