"""Availability of the declaration listener (0018).

One row per listener; ``declaration`` (``main.create_app``) is the only one.
Written by ``services.listener_start`` and read by step 7c of
``session_operator_end``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base

#: The one listener this table tracks: ``main.create_app``, which serves
#: ``PUT /v1/agent_sessions/{uuid}``.
DECLARATION_LISTENER = "declaration"


class ListenerStart(Base):
    __tablename__ = "listener_starts"

    listener: Mapped[str] = mapped_column(Text, primary_key=True)
    #: Start of the current continuous availability window.
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    #: Last heartbeat.
    last_seen_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    #: The listener's writer identity; how it is generated is documented at
    #: ``main.LISTENER_WRITER_ID``.
    writer_id: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint(
            f"listener IN ('{DECLARATION_LISTENER}')", name="listener_starts_listener_check"
        ),
    )
