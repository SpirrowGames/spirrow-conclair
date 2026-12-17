"""Audit of ``session_operator_end`` (T-conclair-session-operator-end-without-claim-token).

One row per loop session closed without its claim token, written in the
same transaction as the close (D-3 of spirrow-mindwire msg-11737; v1 §3 of
msg-166). It lives outside ``chatroom_events`` on purpose: an unknown action
row there would break every ``GET /events`` reader (msg-11729).

D-3's ``closed_by`` is split in two (Obj-1-3 of msg-11739):
``authenticated_principal`` -- the principal the server authorised -- and
``claimed_os_user`` -- what the caller says it ran as, recorded and never
used for authorisation. Migration 0016 refuses UPDATE and DELETE.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, Text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from spirrow_conclair.models import Base


class AgentSessionOperatorEnd(Base):
    __tablename__ = "agent_session_operator_ends"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    cc_session_uuid: Mapped[str] = mapped_column(
        Text, ForeignKey("agent_sessions.cc_session_uuid"), nullable=False, unique=True
    )
    authenticated_principal: Mapped[str] = mapped_column(Text, nullable=False)
    claimed_os_user: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    closed_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    ruling: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(evidence_json) = 'object'",
            name="agent_session_operator_ends_evidence_object_check",
        ),
    )
