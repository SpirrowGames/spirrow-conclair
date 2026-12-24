"""Identity registry copy and identity-warning counters.

T-identity-required-and-auto-read-cursor v2 §1-§2 (msg-064), v3 (msg-066),
v4 (msg-068). Schema: ``alembic/versions/0015_identity_registry.py``.

The copy is a typo guard, not an authority (msg-061 D-5): a name being in
``chatroom_identities`` never grants anything. It only decides whether a
chatroom call's self-declared identity is counted as ``unknown``.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base


class ChatroomIdentity(Base):
    __tablename__ = "chatroom_identities"

    #: Exact string as Magickit's registry stores it. Compared verbatim, no
    #: normalisation (the same rule as ``services.relay_policy.RELAY_PERSONAS``).
    name: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("name", name="chatroom_identities_pkey"),)


class IdentityRegistryMeta(Base):
    """Singleton (``id = 1``) row; inserted by migration 0015, never by the app."""

    __tablename__ = "chatroom_identity_registry_meta"

    id: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    #: NULL until the first successful ``PUT /v1/identities``.
    generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    names_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="chatroom_identity_registry_meta_pkey"),
        CheckConstraint("id = 1", name="chatroom_identity_registry_meta_singleton"),
    )


class IdentityWarning(Base):
    __tablename__ = "identity_warnings"

    day: Mapped[date] = mapped_column(Date, nullable=False)
    route: Mapped[str] = mapped_column(Text, nullable=False)
    #: ``missing`` | ``unknown``.
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    #: ``''`` when ``reason = missing`` (part of the primary key, so not NULL).
    identity: Mapped[str] = mapped_column(Text, nullable=False)
    count: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint(
            "day", "route", "reason", "identity", name="identity_warnings_pkey"
        ),
        CheckConstraint(
            "reason IN ('missing', 'unknown')", name="identity_warnings_reason_check"
        ),
    )
