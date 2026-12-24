"""relay open: one decision per open request (T-conclair-relay-open-thread)

Design: spirrow-magickit/T-chatroom-relay-open-thread v2 (msg-2309), the
Conclair half routed here by spirrow-conclair/T-conclair-relay-open-thread
(msg-287). The number is 0019 because ``0013_message_idempotency_keys.py``
already carries revision "0014" and 0015-0018 follow it (msg-290).

* ``uq_messages_relay_open_decision`` -- a partial UNIQUE expression index on
  ``(relay_origin->>'origin_project', relay_origin->>'origin_thread',
  relay_origin->>'request_msg_id')`` for rows whose ``relay_origin->>'kind'``
  is ``approved-open`` or ``open-rejected`` (v2 Obj-1-1). Approval and
  rejection share the index, so a stage-2 request is decided at most once
  at the DB layer (v2 Obj-1-2); the route-level re-check under the origin
  row lock is the first line and this index is the last.
* A pre-flight check: the ``relay-opened`` tag is reserved for threads the
  relay-open routes create, and the depth rule reads ``relay_origin`` rather
  than the tag (v1 §1-3, kept by v2). If a thread carries the tag but its
  opening msg (the one named by ``threads.created_by_msg``) has no
  server-written ``relay_origin`` of kind ``open`` / ``approved-open``, the
  upgrade aborts so an operator looks at it instead of the tag silently
  meaning two things. Threads the relay-open routes created are exempt, so
  a downgrade followed by a re-upgrade passes (pinned by
  ``tests/integration/test_migration_relay_open_decisions.py::
  test_0019_upgrade_use_downgrade_upgrade``).

Downgrade drops the index only.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

RELAY_OPEN_DECISION_UNIQUE = "uq_messages_relay_open_decision"
RESERVED_TAG = "relay-opened"


def upgrade() -> None:
    bind = op.get_bind()
    clashing = bind.execute(
        sa.text(
            # A thread the relay opened itself (its opening msg, the one named
            # by created_by_msg, carries server-written relay_origin of an open
            # kind) legitimately has the tag, e.g. after a downgrade to 0018
            # and a re-upgrade; only other threads clash. msg-ids are allocated
            # per project, so the opening msg is not msg-001 in general.
            "SELECT t.project, t.thread_id FROM threads t "
            "WHERE t.tags @> CAST(:tag AS jsonb) AND NOT EXISTS ("
            "SELECT 1 FROM messages m WHERE m.project = t.project "
            "AND m.thread_id = t.thread_id AND m.msg_id = t.created_by_msg "
            "AND m.relay_origin->>'kind' IN ('open', 'approved-open')) "
            "ORDER BY t.project, t.thread_id"
        ),
        {"tag": f'["{RESERVED_TAG}"]'},
    ).all()
    if clashing:
        names = ", ".join(f"{p}/{t}" for p, t in clashing)
        raise RuntimeError(
            f"migration 0019: the tag {RESERVED_TAG!r} is reserved for "
            f"relay-opened threads, but these threads already carry it: {names}. "
            "Remove the tag from them and rerun."
        )
    op.execute(
        f"CREATE UNIQUE INDEX {RELAY_OPEN_DECISION_UNIQUE} ON messages "
        "((relay_origin->>'origin_project'), (relay_origin->>'origin_thread'), "
        "(relay_origin->>'request_msg_id')) "
        "WHERE relay_origin->>'kind' IN ('approved-open', 'open-rejected')"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {RELAY_OPEN_DECISION_UNIQUE}")
