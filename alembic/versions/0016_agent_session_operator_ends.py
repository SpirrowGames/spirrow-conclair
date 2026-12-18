"""agent_session_operator_ends (T-conclair-session-operator-end-without-claim-token)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-17

Design: spirrow-conclair/T-conclair-session-operator-end-without-claim-token
v1 §3 (msg-166), as amended by v2 Obj-3 / Obj-5 (msg-168); D-3 of
spirrow-mindwire msg-11737.

The audit of ``session_operator_end``: one row per loop session closed
without its claim token, INSERTed in the same transaction that writes
``agent_sessions.ended_at``. Not in ``chatroom_events`` (msg-11729: an
unknown action there breaks every ``GET /events`` reader).

* ``cc_session_uuid`` -- FK to ``agent_sessions`` and UNIQUE: a row is
  closed this way at most once.
* ``authenticated_principal`` / ``claimed_os_user`` -- D-3's ``closed_by``
  split in two (msg-11739 Obj-1-3). Only the principal is authorised.
* ``host`` -- the row's host at close time.
* ``evidence_json`` -- the dry-run JSON as sent; CHECK: an object.
* trigger ``agent_session_operator_ends_append_only`` (BEFORE UPDATE OR
  DELETE) raises SQLSTATE ``CP002``. TRUNCATE is not a row event and is
  not refused (the integration fixtures use it between tests).

**Rolling back.** ``downgrade()`` drops the trigger, its function and the
table -- and every audit row with it.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

TABLE = "agent_session_operator_ends"
TRIGGER = "agent_session_operator_ends_append_only"
TRIGGER_FN = "agent_session_operator_ends_append_only_fn"
#: SQLSTATE the trigger raises. Class ``CP`` is not used by Postgres itself;
#: ``CP001`` is 0013's.
APPEND_ONLY_SQLSTATE = "CP002"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger, sa.Identity(), nullable=False),
        sa.Column("cc_session_uuid", sa.Text, nullable=False),
        sa.Column("authenticated_principal", sa.Text, nullable=False),
        sa.Column("claimed_os_user", sa.Text, nullable=False),
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("closed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("ruling", sa.Text, nullable=False),
        sa.Column("evidence_json", JSONB, nullable=False),
        sa.PrimaryKeyConstraint("id", name=f"{TABLE}_pkey"),
        sa.ForeignKeyConstraint(
            ["cc_session_uuid"],
            ["agent_sessions.cc_session_uuid"],
            name=f"{TABLE}_cc_session_uuid_fkey",
        ),
        sa.UniqueConstraint("cc_session_uuid", name=f"{TABLE}_cc_session_uuid_key"),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_json) = 'object'",
            name=f"{TABLE}_evidence_object_check",
        ),
    )
    op.execute(
        f"""
        CREATE FUNCTION {TRIGGER_FN}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION
                '{TABLE} is append-only (% refused on id %)', TG_OP, OLD.id
                USING ERRCODE = '{APPEND_ONLY_SQLSTATE}';
        END;
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE OR DELETE ON {TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FN}()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {TRIGGER_FN}()")
    op.drop_table(TABLE)
