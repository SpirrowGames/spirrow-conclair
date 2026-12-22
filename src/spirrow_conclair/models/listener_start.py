"""When a listener last started (0018).

One row per listener; ``declaration`` (``main.create_app``) is the only one.
Written by ``services.listener_start.record_listener_start`` and read by
step 7c of ``session_operator_end``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Text
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base

LISTENERS = ("declaration",)


class ListenerStart(Base):
    __tablename__ = "listener_starts"

    listener: Mapped[str] = mapped_column(Text, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("listener IN ('declaration')", name="listener_starts_listener_check"),
    )
