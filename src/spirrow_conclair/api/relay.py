"""Relay route: post one msg into a referenced thread on a persona's turn.

``POST /v1/projects/{project}/threads/{thread_id}/relay`` -- mounted on the
UDS principal app only (``principal_app``), never on the TCP app.

Design: T-conclair-relay-principal-surface v1 §4 (msg-027) as amended by v2
(msg-029: lock-then-decide, ``RelayTargetIsOrigin`` withdrawn) and v3
(msg-031). The Magickit side is spirrow-magickit/T-chatroom-relay-
authenticated-post v3 (msg-2276); its M-3 text was not read by this
implementation, so the check list below follows msg-027 §4 as written.

Order inside the route, and why:

1. Request-only checks, before any transaction: identifier shapes,
   persona, principal, marker in body.
2. ``fetch_thread_or_raise`` on origin and target -- **existence only**
   (404). Nothing read here is used to decide.
3. ``lock_thread`` on both rows in ascending ``thread_id`` order. After it,
   ``origin.status`` is the committed value at lock time (``lock_thread``'s
   contract), and every later check is a fresh SQL statement under READ
   COMMITTED.
4. a (origin terminal) -> b (head) -> c (turn) -> d (reference) ->
   duplicate -> write through ``post_message_in_session``.

``tests/unit/test_relay_lock_order.py`` pins step 3 before step 4: every
``.status`` read in ``relay`` comes after the last ``lock_thread`` call.

Lock functions are looked up on the ``messages`` module at call time
(``messages_api.lock_thread``), not imported by name, so the race tests can
place a seam in front of the lock.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.api import messages as messages_api
from spirrow_conclair.config import Settings
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import (
    ChatroomRelayHeaderError,
    ChatroomRelayPermissionError,
    ChatroomRelayStateError,
    ChatroomRelayUnprocessableError,
    ChatroomThreadResolvedError,
)
from spirrow_conclair.models import Message
from spirrow_conclair.schemas.uds import RelayRequest, RelayResponse
from spirrow_conclair.services import integrity as integrity_svc
from spirrow_conclair.services.identity import ViaHttp, note_identity
from spirrow_conclair.services.thread_rollup import msg_num_expr

router = APIRouter(
    prefix="/v1/projects/{project}/threads/{thread_id}/relay",
    tags=["relay"],
)

#: Personas the relay may act for. Exact match, no normalisation
#: (ADR-2026-05-29-11 is about partition keys; a relay persona is compared
#: verbatim so ``bohr`` is not ``Bohr``).
RELAY_PERSONAS: frozenset[str] = frozenset({"Bohr"})

IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", re.ASCII)
HEAD_MSG_ID_RE = re.compile(r"msg-[0-9]+", re.ASCII)
#: Case-insensitive: a body carrying the marker in any case is refused.
RELAY_MARKER = "mindwire:relay"
RELAY_KIND_POST = "post"

ProjectPath = Annotated[str, Path(min_length=1, max_length=200)]
ThreadIdPath = Annotated[str, Path(min_length=1, max_length=200)]


def _settings(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


SettingsFromApp = Annotated[Settings, Depends(_settings)]


def check_identifiers(**values: str) -> None:
    """Refuse any identifier that cannot be written into the header verbatim.

    ``fullmatch`` (``$`` would accept a trailing ``\\n``) with ``re.ASCII``,
    plus an explicit CR / LF refusal that does not depend on the pattern.
    Pinned by ``tests/unit/test_relay_identifiers.py``.
    """
    bad: list[str] = []
    for name, value in values.items():
        pattern = HEAD_MSG_ID_RE if name == "head_msg_id" else IDENTIFIER_RE
        if "\r" in value or "\n" in value or pattern.fullmatch(value) is None:
            bad.append(name)
    if bad:
        raise ChatroomRelayUnprocessableError(
            "RelayIdentifierNotRepresentable",
            f"relay identifiers not representable: {bad}",
            details={"fields": bad},
        )


def build_header(*, project: str, origin: str, head_msg_id: str, persona: str) -> str:
    """The one-line M-5 header. Raises (500) rather than return two lines."""
    header = (
        f"<!-- mindwire:relay v1 origin={project}/{origin} "
        f"head={head_msg_id} persona={persona} -->"
    )
    if "\n" in header or "\r" in header:
        raise ChatroomRelayHeaderError(
            "RelayHeaderNotRepresentable",
            "relay header is not a single line; nothing was stored",
        )
    return header


async def _existing_relay(
    session: AsyncSession, *, project: str, origin: str, head_msg_id: str, target: str
) -> str | None:
    return await session.scalar(
        select(Message.msg_id).where(
            Message.project == project,
            Message.thread_id == target,
            Message.relay_origin["kind"].astext == RELAY_KIND_POST,
            Message.relay_origin["thread_id"].astext == origin,
            Message.relay_origin["head_msg_id"].astext == head_msg_id,
        )
    )


def _duplicate(msg_id: str | None) -> ChatroomRelayStateError:
    return ChatroomRelayStateError(
        "RelayDuplicate",
        "this head has already been relayed to this target",
        details={"msg_id": msg_id},
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RelayResponse,
    summary="Relay a persona's turn into a referenced thread (UDS only)",
)
async def relay(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: RelayRequest,
    session: SessionDep,
    settings: SettingsFromApp,
    via_http: ViaHttp = False,
) -> RelayResponse:
    if via_http:
        await note_identity(session, route="uds:relay", identity=body.persona)
    origin_id = thread_id
    check_identifiers(
        project=project,
        origin=origin_id,
        target=body.target,
        persona=body.persona,
        head_msg_id=body.head_msg_id,
    )
    if body.persona not in RELAY_PERSONAS:
        raise ChatroomRelayPermissionError(
            "RelayRoleNotAllowed",
            f"persona '{body.persona}' may not relay",
            details={"persona": body.persona},
        )
    relay_principal = settings.relay_principal
    # Compared with the configured principal only -- never with `author`
    # (ADR-2026-05-27-09 D-4). Empty config refuses every relay.
    if not relay_principal or body.authenticated_principal != relay_principal:
        raise ChatroomRelayPermissionError(
            "RelayPrincipalNotAllowed",
            "this principal may not relay",
        )
    if RELAY_MARKER in body.content.lower():
        raise ChatroomRelayUnprocessableError(
            "RelayMarkerInBody",
            f"content must not contain '{RELAY_MARKER}'; the server writes the header",
        )
    header = build_header(
        project=project,
        origin=origin_id,
        head_msg_id=body.head_msg_id,
        persona=body.persona,
    )
    relay_origin: dict[str, Any] = {
        "kind": RELAY_KIND_POST,
        "project": project,
        "thread_id": origin_id,
        "head_msg_id": body.head_msg_id,
        "persona": body.persona,
    }

    try:
        async with session.begin():
            # Existence only (404). Not used to decide anything.
            origin = await integrity_svc.fetch_thread_or_raise(
                session, project=project, thread_id=origin_id
            )
            target = await integrity_svc.fetch_thread_or_raise(
                session, project=project, thread_id=body.target
            )
            # Ascending thread_id, so two relays in opposite directions take
            # the rows in the same order. Same thread twice -> one lock.
            to_lock = {origin.thread_id: origin, target.thread_id: target}
            for key in sorted(to_lock):
                await messages_api.lock_thread(session, to_lock[key])

            # a -- origin terminal. `origin.status` was reloaded by the lock.
            try:
                integrity_svc.assert_thread_writable(origin)
            except ChatroomThreadResolvedError as exc:
                raise ChatroomRelayStateError(
                    "RelayOriginTerminal",
                    f"origin thread '{origin_id}' is {origin.status}",
                    details={"status": origin.status},
                ) from exc

            # b -- head: newest non-relay msg of origin, read after the lock.
            head = (
                await session.execute(
                    select(Message.msg_id, Message.next_participant)
                    .where(
                        Message.project == project,
                        Message.thread_id == origin_id,
                        Message.relay_origin.is_(None),
                    )
                    .order_by(msg_num_expr().desc())
                    .limit(1)
                )
            ).one_or_none()
            if head is None or head.msg_id != body.head_msg_id:
                raise ChatroomRelayStateError(
                    "RelayStaleHead",
                    f"head of '{origin_id}' is not {body.head_msg_id}",
                    details={"head_msg_id": head.msg_id if head else None},
                )

            # c -- turn: exact match, no normalisation.
            if head.next_participant != body.persona:
                raise ChatroomRelayStateError(
                    "RelayNotYourTurn",
                    f"head {head.msg_id} does not hand the turn to '{body.persona}'",
                    details={"next_participant": head.next_participant},
                )

            # d -- reference: only references written by a principal that
            # is not the relay principal, on a non-relay msg, count.
            refs = (
                await session.scalars(
                    select(Message.references_threads).where(
                        Message.project == project,
                        Message.thread_id == origin_id,
                        Message.authenticated_principal.is_not(None),
                        Message.relay_origin.is_(None),
                        Message.authenticated_principal != relay_principal,
                    )
                )
            ).all()
            if not any(body.target in (r or []) for r in refs):
                raise ChatroomRelayPermissionError(
                    "RelayTargetNotReferenced",
                    f"'{body.target}' is not referenced by an authenticated msg "
                    f"in '{origin_id}'",
                )

            existing = await _existing_relay(
                session,
                project=project,
                origin=origin_id,
                head_msg_id=body.head_msg_id,
                target=body.target,
            )
            if existing is not None:
                raise _duplicate(existing)

            msg_orm, _ = await messages_api.post_message_in_session(
                session,
                project=project,
                thread=target,
                msg_type="report",
                author=body.persona,
                content=f"{header}\n{body.content}",
                references_threads=[],
                role=None,
                next_participant=None,
                disposition=None,
                closes_thread=None,
                embodiment=None,
                authenticated_principal=body.authenticated_principal,
                relay_origin=relay_origin,
            )
            msg_id = msg_orm.msg_id
    except IntegrityError as exc:
        # Lost a race to the partial UNIQUE index: answer like the check
        # above, naming the msg that won.
        if "uq_messages_relay_post" not in str(exc.orig):
            raise
        await session.rollback()
        async with session.begin():
            winner = await _existing_relay(
                session,
                project=project,
                origin=origin_id,
                head_msg_id=body.head_msg_id,
                target=body.target,
            )
        raise _duplicate(winner) from exc

    return RelayResponse(msg_id=msg_id, target=body.target, relay_origin=relay_origin)
