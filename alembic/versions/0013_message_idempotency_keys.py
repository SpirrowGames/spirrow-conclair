"""message_idempotency_keys: keyed chatroom posts (T-conclair-chatroom-post-idempotency-key)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-09

One row per ``(project, thread_id, idempotency_key)``, written by
``post_message_in_session`` in the same transaction as the msg it names.
``request_hash`` / ``body_hash`` are what a retry is compared against
(spirrow-magickit T-unit4-turn-request-idempotency msg-2294 §1).

* PK ``(project, thread_id, idempotency_key)`` -- the uniqueness the feature
  rests on, scoped by thread.
* FK ``(project, msg_id) -> messages`` -- a key row always names a real msg.

No column is added to ``messages``: un-keyed rows and every existing read
path are untouched.

**Numbering.** T-conclair-relay-principal-surface also plans a 0013. Whichever
merges second renumbers itself (its ``revision`` / ``down_revision``).

**Rolling back.** ``downgrade()`` drops the table. Nothing references it; the
msgs it pointed at stay, and only their retry protection is lost.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "message_idempotency_keys",
        sa.Column("project", sa.Text, nullable=False),
        sa.Column("thread_id", sa.Text, nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("msg_id", sa.Text, nullable=False),
        sa.Column("request_hash", sa.Text, nullable=False),
        sa.Column("body_hash", sa.Text, nullable=False),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "project",
            "thread_id",
            "idempotency_key",
            name="message_idempotency_keys_pkey",
        ),
        sa.ForeignKeyConstraint(
            ["project", "msg_id"],
            ["messages.project", "messages.msg_id"],
            name="message_idempotency_keys_msg_fkey",
        ),
    )


def downgrade() -> None:
    op.drop_table("message_idempotency_keys")
