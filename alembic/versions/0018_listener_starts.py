"""listener_starts (T-conclair-operator-end-stage2-prereqs)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-22

Design: spirrow-conclair/T-conclair-operator-end-stage2-prereqs v2.3
(msg-211) step 7c, as corrected by the PR #50 gate, round 1, finding 2.

Step 7c of ``session_operator_end`` refuses a close while the declaration
listener has served for at most 3N: while it was down no declaration could
land, so a row can look stale with its runner alive. The declaration
endpoint is served by ``spirrow-conclair.service`` (``main.create_app``),
a different process from the principal app that serves operator_end, so
the principal app cannot measure that listener's uptime on its own clock.
``main.lifespan`` upserts this table's one row with the database clock on
every startup, right before it serves; operator_end reads it in its own
transaction and compares it on the same database clock.

* ``listener`` -- primary key; CHECK: ``'declaration'`` is the only value.
* ``started_at`` -- ``clock_timestamp()`` of the last successful startup.

A missing row means no declaration listener has started since 0018 was
applied, and step 7c refuses (fail-closed).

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
        sa.CheckConstraint("listener IN ('declaration')", name="listener_starts_listener_check"),
    )


def downgrade() -> None:
    op.drop_table(TABLE)
