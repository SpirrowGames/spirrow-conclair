"""agent_sessions.liveness_interval_s (T-conclair-operator-end-stage2-prereqs)

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-22

Design: spirrow-conclair/T-conclair-operator-end-stage2-prereqs v2 §1
(msg-205) as amended through v2.3 (msg-211), go msg-212; ruling B (msg-204).

The liveness contract between the Mindwire loop runner and Conclair: a
runner that sends ``kind=declare`` every N seconds from a task separate from
the work declares N here on ``start``. ``session_operator_end`` closes only
rows whose value is the contract's N (``LIVENESS_INTERVAL_S``); NULL -- every
row written before the contract, and every hook row -- is refused as
``quiescence_unverifiable`` (fail-closed). The column is write-once like the
other fixed columns (``services.agent_session.FIXED_COLUMNS``). The CHECK
keeps it NULL on every hook row: only a ``source='loop'`` row may carry a
value.

**Rolling back.** ``downgrade()`` drops the column; every row then reads as
"not under the contract", which ``session_operator_end`` of the previous
release did not consult anyway.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

TABLE = "agent_sessions"
CHECK = "agent_sessions_liveness_interval_check"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("liveness_interval_s", sa.SmallInteger, nullable=True))
    op.create_check_constraint(
        CHECK, TABLE, "liveness_interval_s IS NULL OR (source = 'loop' AND liveness_interval_s > 0)"
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.drop_column(TABLE, "liveness_interval_s")
