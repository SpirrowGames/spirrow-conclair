"""messages: add tier_c (the structured Tier-C declaration of a post)

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-25

Design: spirrow-conclair/T-conclair-message-tier-c-field v2 (msg-339,
go msg-340), for spirrow-mindwire/T-tierc-declaration-structured-field v6.

Magickit forwards an optional ``tier_c`` on chatroom posts
(``{v, labels, ask, security_basis}``). Before this revision Conclair had no
field for it, and ``PostMessageRequest`` leaves pydantic's ``extra`` at its
default (``ignore``), so the value would be dropped without an error -- the
same state ``disposition`` was in before 0010.

Conclair stores the value verbatim and returns it verbatim. Validating the
content (``v``, the label set, the limits) is Magickit's job (D-3), so the
one CHECK added here looks at nothing inside the value:

* ``messages_tier_c_shape_check`` -- ``tier_c`` is SQL NULL or a JSON
  object. The floor for a writer that bypasses the API, as in 0010.

**The CHECK ships with the column.** Every existing row is NULL, and NULL
satisfies it, so it is true on arrival.

**Rolling back.** Same policy as 0010: the default rollback is to revert the
API code and leave this revision applied (the column stays, unused).
``downgrade()`` drops the CHECK and the column, and with it every value
written after this revision was applied. Take a ``scripts/backup.sh`` dump
before deploying.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

SHAPE_CHECK = "messages_tier_c_shape_check"


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("tier_c", postgresql.JSONB(), nullable=True),
    )
    # Literal SQL, mirroring the CheckConstraint on models.Message, so a
    # migration never depends on the current shape of the ORM.
    op.create_check_constraint(
        SHAPE_CHECK,
        "messages",
        "tier_c IS NULL OR jsonb_typeof(tier_c) = 'object'",
    )


def downgrade() -> None:
    op.drop_constraint(SHAPE_CHECK, "messages", type_="check")
    op.drop_column("messages", "tier_c")
