"""listener_starts (T-conclair-operator-end-stage2-prereqs)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-22

Design: spirrow-conclair/T-conclair-operator-end-stage2-prereqs v2.3
(msg-211) step 7c, as corrected by the PR #50 gate, rounds 1 and 2.

Step 7c of ``session_operator_end`` refuses a close unless the declaration
listener has been continuously available for more than 3N: while it was down
no declaration could land, so a row can look stale with its runner alive.
The declaration endpoint is served by ``spirrow-conclair.service``
(``main.create_app``), a different process from the principal app that serves
operator_end, so that listener reports its own availability here:

* ``listener`` -- primary key; CHECK: ``'declaration'`` is the only value.
* ``last_seen_at`` -- the database clock at its last heartbeat (written at
  startup and then every ``HEARTBEAT_INTERVAL_S`` while it serves).
* ``started_at`` -- the start of the current availability window: reset to
  the database clock at every startup, and by a heartbeat that finds
  ``last_seen_at`` older than ``AVAILABILITY_GAP_S`` (a gap).

Every write reads ``clock_timestamp()`` inside the UPDATE, after the row
lock, never a value taken before a lock wait. A missing row, a stale
``last_seen_at`` or a window of at most 3N makes step 7c refuse
(fail-closed).

**Rolling back.** ``downgrade()`` drops the table; the previous release
never reads it.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import TIMESTAMP

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TABLE = "listener_starts"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("listener", sa.Text, primary_key=True),
        sa.Column("started_at", TIMESTAMP(timezone=True), nullable=False),
        sa.Column("last_seen_at", TIMESTAMP(timezone=True), nullable=False),
        # The process that owns the row (a uuid generated at each startup).
        sa.Column("writer_id", sa.Text, nullable=False),
        sa.CheckConstraint("listener IN ('declaration')", name="listener_starts_listener_check"),
    )


def downgrade() -> None:
    op.drop_table(TABLE)
