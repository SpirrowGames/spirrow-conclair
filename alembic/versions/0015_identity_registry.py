"""identity registry copy + identity warnings (T-identity-required-and-auto-read-cursor PR1)

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-11

Design: T-identity-required-and-auto-read-cursor v2 §1-§2 (msg-064) as
amended by v3 (msg-066) and v4 (msg-068).

* ``chatroom_identities(name PK)`` -- the copy of Magickit's identity
  registry. Replaced as a whole by ``PUT /v1/identities``; Conclair never
  calls Magickit.
* ``chatroom_identity_registry_meta`` -- a singleton (``id = 1``) holding the
  generation, the names' sha256 and ``synced_at`` of the copy. The row is
  inserted HERE, with every value NULL ("never synced"), so the first PUT
  can always take ``SELECT ... WHERE id = 1 FOR UPDATE`` on an existing row
  (msg-065 Obj-2-2). Nothing in the application creates it.
* ``identity_warnings`` -- per-day counters of chatroom calls whose identity
  was missing or not in the copy, while ``identity_enforcement = warn``. A
  missing identity is stored as ``''`` because the column is part of the
  primary key.

**Rolling back.** ``downgrade()`` drops the three tables. Nothing references
them; the next ``PUT /v1/identities`` after a re-upgrade repopulates the copy.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chatroom_identities",
        sa.Column("name", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("name", name="chatroom_identities_pkey"),
    )
    op.create_table(
        "chatroom_identity_registry_meta",
        sa.Column("id", sa.SmallInteger, nullable=False),
        sa.Column("generation", sa.BigInteger, nullable=True),
        sa.Column("names_sha256", sa.Text, nullable=True),
        sa.Column("synced_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="chatroom_identity_registry_meta_pkey"),
        sa.CheckConstraint("id = 1", name="chatroom_identity_registry_meta_singleton"),
    )
    op.execute(
        "INSERT INTO chatroom_identity_registry_meta "
        "(id, generation, names_sha256, synced_at) VALUES (1, NULL, NULL, NULL)"
    )
    op.create_table(
        "identity_warnings",
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("route", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("identity", sa.Text, nullable=False),
        sa.Column("count", sa.BigInteger, nullable=False),
        sa.PrimaryKeyConstraint(
            "day", "route", "reason", "identity", name="identity_warnings_pkey"
        ),
        sa.CheckConstraint(
            "reason IN ('missing', 'unknown')", name="identity_warnings_reason_check"
        ),
    )


def downgrade() -> None:
    op.drop_table("identity_warnings")
    op.drop_table("chatroom_identity_registry_meta")
    op.drop_table("chatroom_identities")
