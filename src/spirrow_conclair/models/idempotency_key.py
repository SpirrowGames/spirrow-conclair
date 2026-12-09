"""Message idempotency key ORM (T-conclair-chatroom-post-idempotency-key).

One row per ``(project, thread_id, idempotency_key)``: the msg a keyed post
wrote, and the two hashes a retry is compared against. Written only by
``api.messages.post_message_in_session``, in the same transaction as the msg
it points at, so a key row never exists without its msg (and the FK below
makes the converse direction checkable).

A separate table rather than columns on ``messages``: every un-keyed row and
every existing read path stays exactly as it was.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ForeignKeyConstraint, PrimaryKeyConstraint, Text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base


class MessageIdempotencyKey(Base):
    __tablename__ = "message_idempotency_keys"

    project: Mapped[str] = mapped_column(Text, nullable=False)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    msg_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: sha256 of the caller's original request (``idempotency_request``, or
    #: the body itself on a direct call). The replay-check compares this one.
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    #: sha256 of the body actually stored. A retry to the post route must
    #: match this as well as ``request_hash``.
    body_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (
        # The uniqueness the whole feature rests on. Scoped by thread, so the
        # same key in another thread is a different key.
        PrimaryKeyConstraint(
            "project",
            "thread_id",
            "idempotency_key",
            name="message_idempotency_keys_pkey",
        ),
        ForeignKeyConstraint(
            ["project", "msg_id"],
            ["messages.project", "messages.msg_id"],
            name="message_idempotency_keys_msg_fkey",
        ),
    )
