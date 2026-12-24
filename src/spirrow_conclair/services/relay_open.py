"""Relay-open guards that every write path shares.

spirrow-magickit/T-chatroom-relay-open-thread v2 Obj-1-3 (msg-2309): a thread
opened by the relay (its msg-001 carries a non-NULL ``relay_origin``) must
never hand to Fermi. ``post_message_in_session`` is the single function every
write into an existing thread goes through (TCP ``/messages`` and ``/close``,
the web form, the UDS relay), so the check lives there; the relay-open routes
run the same body check on the msg-001 they build.

"Relay-opened" is read from the server-only ``relay_origin`` column, never
from the ``relay-opened`` tag (v1 §1-3, kept by v2).
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.exceptions import ChatroomForbiddenHandoffError
from spirrow_conclair.models import Message, Thread

#: The persona no relay-opened thread may hand to.
FORBIDDEN_HANDOFF_PERSONA = "Fermi"

#: A body line that hands to Fermi. Whole-line match, case-insensitive: this
#: is a tightening, so ADR-11's no-normalisation rule for permission checks
#: does not apply (v2 Obj-1-3).
_FORBIDDEN_LINE_RE = re.compile(r"NEXT:\s*Fermi\s*", re.IGNORECASE)


def forbidden_handoff_via(next_participant: str | None, content: str) -> str | None:
    """Where ``content`` / ``next_participant`` hand to Fermi, or ``None``.

    Returns ``"next_participant"`` when the structured field names Fermi
    (case-insensitively, after stripping), ``"content"`` when some body line
    matches ``NEXT:\\s*Fermi\\s*`` as a whole line, else ``None``. Pinned by
    ``tests/unit/test_relay_open_guards.py::test_forbidden_handoff_via``.
    """
    if (
        next_participant is not None
        and next_participant.strip().casefold() == FORBIDDEN_HANDOFF_PERSONA.casefold()
    ):
        return "next_participant"
    if any(_FORBIDDEN_LINE_RE.fullmatch(line) for line in content.splitlines()):
        return "content"
    return None


def raise_forbidden_handoff(via: str, *, project: str, thread_id: str) -> None:
    raise ChatroomForbiddenHandoffError(
        f"thread {project}/{thread_id} was opened by the relay and cannot "
        f"hand to {FORBIDDEN_HANDOFF_PERSONA}",
        details={"via": via},
    )


async def is_relay_opened(session: AsyncSession, thread: Thread) -> bool:
    """True when the thread's opening msg carries a ``relay_origin``."""
    origin = await session.scalar(
        select(Message.relay_origin).where(
            Message.project == thread.project,
            Message.msg_id == thread.created_by_msg,
        )
    )
    return origin is not None


async def assert_no_forbidden_handoff(
    session: AsyncSession,
    *,
    thread: Thread,
    next_participant: str | None,
    content: str,
) -> None:
    """Refuse a handoff to Fermi in a relay-opened thread (422).

    The body/field check runs first, so an ordinary post costs no query.
    Pinned by ``tests/unit/test_relay_open_guards.py`` (the pure part) and
    ``tests/integration/test_relay_open_guards.py`` (the route wiring).
    """
    via = forbidden_handoff_via(next_participant, content)
    if via is None:
        return
    if await is_relay_opened(session, thread):
        raise_forbidden_handoff(via, project=thread.project, thread_id=thread.thread_id)
