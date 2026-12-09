"""messages.authenticated_principal + relay_origin (T-conclair-relay-principal-surface)

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-09

Design: spirrow-conclair/T-conclair-relay-principal-surface v1 §1 (msg-027),
v2 (msg-029), v3 (msg-031); the Magickit side is
spirrow-magickit/T-chatroom-relay-authenticated-post v3 (msg-2276).

Two nullable columns. Every row written before this revision stays NULL in
both, and every row written through the TCP app stays NULL in both: only the
UDS principal app writes them.

* ``authenticated_principal TEXT`` -- who authenticated the write
  (``google:<email>`` / ``tailnet:<node>``). Never compared with ``author``
  (ADR-2026-05-27-09 D-4).
* ``relay_origin JSONB`` -- ``{kind, project, thread_id, head_msg_id,
  persona}``, set only by the server on a relay. ``kind`` is ``post`` today;
  it is carried from the start so a later ``open`` relay
  (T-chatroom-relay-open-thread) does not need to reshape the column.

Constraints:

* ``messages_relay_origin_principal_check`` -- a relay row always names its
  principal.
* ``messages_relay_origin_shape_check`` -- ``relay_origin`` is an object.
* ``uq_messages_relay_post`` -- partial UNIQUE over (origin project, origin
  thread, head, target thread) for ``kind = 'post'``: one relay per head per
  target. ``project`` is both the origin's and the target's project.
* trigger ``messages_principal_immutable`` (BEFORE UPDATE) -- on a row that
  carries a principal, ``references_threads`` / ``authenticated_principal`` /
  ``relay_origin`` cannot change; on any row, a NULL principal or
  ``relay_origin`` cannot later become non-NULL. Nothing UPDATEs ``messages``
  today (searched src / alembic / scripts at design time, msg-027 §0.3), so
  this guards a future write path, not a current one. Raises SQLSTATE
  ``CP001``.

**Rolling back.** ``downgrade()`` drops the trigger, its function, the index,
the constraints and both columns -- and every recorded principal with them.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

PRINCIPAL_CHECK = "messages_relay_origin_principal_check"
SHAPE_CHECK = "messages_relay_origin_shape_check"
RELAY_POST_UNIQUE = "uq_messages_relay_post"
TRIGGER = "messages_principal_immutable"
TRIGGER_FN = "messages_principal_immutable_fn"
#: SQLSTATE the trigger raises. Class ``CP`` is not used by Postgres itself.
IMMUTABLE_SQLSTATE = "CP001"


def upgrade() -> None:
    op.add_column(
        "messages", sa.Column("authenticated_principal", sa.Text, nullable=True)
    )
    op.add_column("messages", sa.Column("relay_origin", JSONB, nullable=True))
    # Literal SQL that mirrors models.Message, so the migration never depends
    # on the current shape of the ORM.
    op.create_check_constraint(
        PRINCIPAL_CHECK,
        "messages",
        "relay_origin IS NULL OR authenticated_principal IS NOT NULL",
    )
    op.create_check_constraint(
        SHAPE_CHECK,
        "messages",
        "relay_origin IS NULL OR jsonb_typeof(relay_origin) = 'object'",
    )
    op.execute(
        f"CREATE UNIQUE INDEX {RELAY_POST_UNIQUE} ON messages "
        "(project, (relay_origin->>'thread_id'), (relay_origin->>'head_msg_id'), "
        "thread_id) WHERE relay_origin->>'kind' = 'post'"
    )
    op.execute(
        f"""
        CREATE FUNCTION {TRIGGER_FN}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.authenticated_principal IS NOT NULL AND (
                NEW.references_threads IS DISTINCT FROM OLD.references_threads
                OR NEW.authenticated_principal IS DISTINCT FROM OLD.authenticated_principal
                OR NEW.relay_origin IS DISTINCT FROM OLD.relay_origin
            ) THEN
                RAISE EXCEPTION
                    'messages %/%: references_threads / authenticated_principal / '
                    'relay_origin are immutable on a principal row',
                    OLD.project, OLD.msg_id
                    USING ERRCODE = '{IMMUTABLE_SQLSTATE}';
            END IF;
            IF (OLD.authenticated_principal IS NULL
                    AND NEW.authenticated_principal IS NOT NULL)
               OR (OLD.relay_origin IS NULL AND NEW.relay_origin IS NOT NULL) THEN
                RAISE EXCEPTION
                    'messages %/%: a NULL authenticated_principal / '
                    'relay_origin cannot be filled in later',
                    OLD.project, OLD.msg_id
                    USING ERRCODE = '{IMMUTABLE_SQLSTATE}';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {TRIGGER} BEFORE UPDATE ON messages "
        f"FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FN}()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {TRIGGER} ON messages")
    op.execute(f"DROP FUNCTION IF EXISTS {TRIGGER_FN}()")
    op.execute(f"DROP INDEX IF EXISTS {RELAY_POST_UNIQUE}")
    op.drop_constraint(SHAPE_CHECK, "messages", type_="check")
    op.drop_constraint(PRINCIPAL_CHECK, "messages", type_="check")
    op.drop_column("messages", "relay_origin")
    op.drop_column("messages", "authenticated_principal")
