"""messages/threads: cross-project relay target (T-conclair-cross-project-references-and-relay-target)

Revision ID: 0021
Revises: 0020
Create Date: 2027-01-01

Design: spirrow-conclair/T-conclair-cross-project-references-and-relay-target
msg-354 (X-1..X-9) as amended by msg-357, msg-360, msg-366, and the human
ruling msg-365 (the relay post no longer requires a principal).

Preconditions (the migration aborts, changing nothing, when one fails):

* **X-2** -- no existing ``threads.thread_id`` contains ``/``. After this
  revision ``<project>/<thread-id>`` splits at the first ``/``, so a thread
  id with a ``/`` would be unaddressable.
* **Obj-2-1** -- no relay *post* row lacks ``relay_origin->>'project'``.
  The condition is ``relay_origin IS NOT NULL AND kind = 'post' AND project
  IS NULL``: ordinary rows (``relay_origin`` SQL NULL) never match, and the
  relay-open decision kinds (``approved-open`` / ``open-rejected``, 0019)
  legitimately carry ``origin_project`` instead of ``project``.

Changes:

* **X-2 CHECK** -- ``threads_thread_id_no_slash_check``: a new thread id may
  not contain ``/``. True on arrival because of the precondition above.

* **Post project CHECK** -- ``messages_relay_post_project_check``: a relay
  post must carry ``relay_origin->>'project'`` (missing or JSON null is
  refused). Without it two posts lacking the project would be distinct in
  the unique index below. True on arrival because of the Obj-2-1 pre-flight.
* **X-3 unique index** -- ``uq_messages_relay_post`` gains
  ``relay_origin->>'project'``: the row's ``project`` is now the *target's*
  project, so the origin's project must be part of the duplicate key.
* **X-5b CHECK** -- ``messages_relay_origin_principal_check`` becomes
  ``relay_origin IS NULL OR (relay_origin->>'kind' = 'post') IS TRUE OR
  authenticated_principal IS NOT NULL``. Only a relay *post* may be written
  without a principal; every other kind still needs one. ``IS TRUE`` is
  load-bearing (Obj-4-1): without it a row whose ``kind`` is missing or JSON
  null evaluates to SQL NULL, which a CHECK accepts.
* **X-5b trigger** -- a relay row is immutable whether or not it names a
  principal: the first guard becomes ``OLD.authenticated_principal IS NOT
  NULL OR OLD.relay_origin IS NOT NULL``. Without it a principal-less relay
  row could have its ``relay_origin`` set back to NULL and re-enter the turn
  computation as an ordinary msg. The second guard (a NULL ``relay_origin``
  cannot be filled in later) is unchanged from 0013.

**Rolling back.** ``downgrade()`` restores 0013's CHECK, index and trigger
body. It fails in two cases, and both need a controlled repair (a dump, then
a maintenance session that disables the immutability trigger for the
repair), because an ordinary UPDATE cannot change a relay row after 0021:

* a principal-less relay post exists -- 0013's CHECK rejects it;
* two relay posts from different origin projects share origin thread id,
  head and target -- they collide in 0013's narrower unique index.

Take a ``scripts/backup.sh`` dump before deploying.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

PRINCIPAL_CHECK = "messages_relay_origin_principal_check"
NO_SLASH_CHECK = "threads_thread_id_no_slash_check"
POST_PROJECT_CHECK = "messages_relay_post_project_check"
#: A relay post names its origin project: it is part of the duplicate key,
#: and a NULL there would be distinct in the unique index (PR #57 gate #1).
POST_PROJECT_CHECK_SQL = (
    "relay_origin IS NULL "
    "OR (relay_origin->>'kind' = 'post') IS NOT TRUE "
    "OR relay_origin->>'project' IS NOT NULL"
)
RELAY_POST_UNIQUE = "uq_messages_relay_post"
NEW_UNIQUE_SQL = (
    f"CREATE UNIQUE INDEX {RELAY_POST_UNIQUE} ON messages "
    "(project, (relay_origin->>'project'), (relay_origin->>'thread_id'), "
    "(relay_origin->>'head_msg_id'), thread_id) WHERE relay_origin->>'kind' = 'post'"
)
OLD_UNIQUE_SQL = (
    f"CREATE UNIQUE INDEX {RELAY_POST_UNIQUE} ON messages "
    "(project, (relay_origin->>'thread_id'), (relay_origin->>'head_msg_id'), "
    "thread_id) WHERE relay_origin->>'kind' = 'post'"
)
TRIGGER_FN = "messages_principal_immutable_fn"
#: Same SQLSTATE as 0013.
IMMUTABLE_SQLSTATE = "CP001"

NEW_PRINCIPAL_CHECK_SQL = (
    "relay_origin IS NULL "
    "OR (relay_origin->>'kind' = 'post') IS TRUE "
    "OR authenticated_principal IS NOT NULL"
)
OLD_PRINCIPAL_CHECK_SQL = "relay_origin IS NULL OR authenticated_principal IS NOT NULL"

SLASH_THREADS_SQL = (
    "SELECT project, thread_id FROM threads WHERE position('/' in thread_id) > 0 "
    "ORDER BY project, thread_id"
)
POST_WITHOUT_PROJECT_SQL = (
    "SELECT project, msg_id FROM messages "
    "WHERE relay_origin IS NOT NULL "
    "AND relay_origin->>'kind' = 'post' "
    "AND relay_origin->>'project' IS NULL "
    "ORDER BY project, msg_id"
)


def _trigger_fn(first_guard: str) -> str:
    return f"""
        CREATE OR REPLACE FUNCTION {TRIGGER_FN}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF ({first_guard}) AND (
                NEW.references_threads IS DISTINCT FROM OLD.references_threads
                OR NEW.authenticated_principal IS DISTINCT FROM OLD.authenticated_principal
                OR NEW.relay_origin IS DISTINCT FROM OLD.relay_origin
            ) THEN
                RAISE EXCEPTION
                    'messages %/%: references_threads / authenticated_principal / '
                    'relay_origin are immutable on a principal or relay row',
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


def upgrade() -> None:
    bind = op.get_bind()
    slashed = bind.execute(sa.text(SLASH_THREADS_SQL)).all()
    if slashed:
        names = ", ".join(f"{p}/{t}" for p, t in slashed)
        raise RuntimeError(
            "migration 0021: thread ids may no longer contain '/', "
            f"but these threads do: {names}. Rename them and rerun."
        )
    missing = bind.execute(sa.text(POST_WITHOUT_PROJECT_SQL)).all()
    if missing:
        names = ", ".join(f"{p}/{m}" for p, m in missing)
        raise RuntimeError(
            "migration 0021: relay post rows without relay_origin.project: "
            f"{names}. Back-fill them and rerun."
        )
    op.create_check_constraint(NO_SLASH_CHECK, "threads", "position('/' in thread_id) = 0")
    op.create_check_constraint(POST_PROJECT_CHECK, "messages", POST_PROJECT_CHECK_SQL)
    op.execute(f"DROP INDEX IF EXISTS {RELAY_POST_UNIQUE}")
    op.execute(NEW_UNIQUE_SQL)
    op.drop_constraint(PRINCIPAL_CHECK, "messages", type_="check")
    op.create_check_constraint(PRINCIPAL_CHECK, "messages", NEW_PRINCIPAL_CHECK_SQL)
    op.execute(
        _trigger_fn(
            "OLD.authenticated_principal IS NOT NULL OR OLD.relay_origin IS NOT NULL"
        )
    )


def downgrade() -> None:
    op.execute(_trigger_fn("OLD.authenticated_principal IS NOT NULL"))
    op.drop_constraint(PRINCIPAL_CHECK, "messages", type_="check")
    op.create_check_constraint(PRINCIPAL_CHECK, "messages", OLD_PRINCIPAL_CHECK_SQL)
    op.drop_constraint(NO_SLASH_CHECK, "threads", type_="check")
    op.drop_constraint(POST_PROJECT_CHECK, "messages", type_="check")
    op.execute(f"DROP INDEX IF EXISTS {RELAY_POST_UNIQUE}")
    op.execute(OLD_UNIQUE_SQL)
