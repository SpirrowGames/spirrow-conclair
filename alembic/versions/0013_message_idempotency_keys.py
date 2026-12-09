"""message_idempotency_keys: keyed chatroom posts (T-conclair-chatroom-post-idempotency-key)

Revision ID: 0014
Revises: 0013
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

**Numbering.** Written as 0013; T-conclair-relay-principal-surface (PR #43,
``0013_messages_authenticated_principal``) merged first and took 0013, so this
revision is 0014 on top of it. The file keeps its original name because a
rename removes a path, which this lane does not do; alembic orders by
``revision`` / ``down_revision``, not by file name.

**Rolling back.** ``downgrade()`` drops the table. Nothing references it; the
msgs it pointed at stay, and only their retry protection is lost.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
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
