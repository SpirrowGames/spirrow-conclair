"""Relay open, stage 2: a human approves or rejects a cross-project open request.

``POST /v1/relay-open-requests/approve`` and ``.../reject`` -- mounted on the
UDS principal app only. ``GET /v1/projects/{p}/threads/{t}/open-requests``
-- read-only, on the TCP app, for Magickit's card.

Design: spirrow-magickit/T-chatroom-relay-open-thread v1 §2 (msg-2307) as
revised by v2 (msg-2309). Approve and reject are one mutually exclusive,
one-shot transition (Obj-1-2), each one transaction (Obj-1-4):

1. ``lock_thread`` on the origin row.
2. project advisory locks, ascending project name (origin and destination;
   once if they are the same). 3. the global relay-open lock.
4. re-read the request msg, re-parse it with the one parser, compare sha.
5. already decided / withdrawn / expired / origin terminal / destination
   project missing -- in that order.
6. (approve) create the thread and msg-001. 7. write the origin report.

Any failure rolls the whole transaction back. Migration 0019's index is the
last line behind step 5's "already decided" (two decisions racing).

The principal must be ``tailnet:`` -- the human Magickit authenticated at the
deploy-approval door. The relay principal and ``google:`` are refused.
The two reports are authored by the identity ``human`` (the decision is a
person's), with the deciding principal recorded in ``authenticated_principal``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.api import messages as messages_api
from spirrow_conclair.api import relay_open as relay_open_api
from spirrow_conclair.api.relay import (
    ProjectPath,
    SettingsFromApp,
    ThreadIdPath,
    check_identifiers,
)
from spirrow_conclair.api.relay_open import (
    build_open_header,
    take_global_lock,
    take_project_locks,
)
from spirrow_conclair.config import Settings
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import (
    ChatroomRelayPermissionError,
    ChatroomRelayStateError,
    ChatroomRelayUnprocessableError,
    ChatroomThreadResolvedError,
)
from spirrow_conclair.models import ChatroomEvent, Message, Thread
from spirrow_conclair.schemas.reserved_tags import RELAY_OPENED_TAG
from spirrow_conclair.schemas.uds import RelayOpenDecisionRequest, RelayOpenDecisionResponse
from spirrow_conclair.services import integrity as integrity_svc
from spirrow_conclair.services import read_cursor as read_cursor_svc
from spirrow_conclair.services.msg_id_allocator import allocate_next_msg_id, parse_msg_id
from spirrow_conclair.services.open_request_state import (
    KIND_APPROVED,
    KIND_APPROVED_REPORT,
    KIND_REJECTED,
    RequestState,
    decision_row,
    request_states,
)

router = APIRouter(prefix="/v1/relay-open-requests", tags=["relay"])
read_router = APIRouter(
    prefix="/v1/projects/{project}/threads/{thread_id}/open-requests", tags=["relay"]
)

DECIDER_AUTHOR = "human"
TAILNET_PREFIX = "tailnet:"
DECISION_INDEX = "uq_messages_relay_open_decision"


def _check_decider(body: RelayOpenDecisionRequest, settings: Settings) -> None:
    principal = body.authenticated_principal
    if not principal.startswith(TAILNET_PREFIX) or principal == settings.relay_principal:
        raise ChatroomRelayPermissionError(
            "RelayDecisionPrincipalNotAllowed",
            "only a tailnet: principal (a person) may decide an open request",
        )
    check_identifiers(
        project=body.origin_project,
        origin=body.origin_thread,
        head_msg_id=body.request_msg_id,
    )


def _already_decided(decided: tuple[str, str] | None) -> ChatroomRelayStateError:
    return ChatroomRelayStateError(
        "RelayRequestAlreadyDecided",
        "this open request has already been decided",
        details={"decided_by": list(decided) if decided else None},
    )


async def _locked_request(
    session: AsyncSession,
    body: RelayOpenDecisionRequest,
    settings: Settings,
) -> tuple[Thread, RequestState, datetime]:
    """Steps 1-5, inside the caller's transaction.

    The first read under the origin lock only finds the destination project
    so its lock can be taken; the authoritative state (expiry included) is
    derived again with a clock read after every lock is held.
    """
    origin = await integrity_svc.fetch_thread_or_raise(
        session, project=body.origin_project, thread_id=body.origin_thread
    )
    await messages_api.lock_thread(session, origin)
    ttl = timedelta(days=settings.relay_open_request_ttl_days)

    async def _state(now: datetime) -> RequestState:
        states = await request_states(
            session,
            project=body.origin_project,
            thread_id=body.origin_thread,
            now=now,
            ttl=ttl,
            only_msg_id=body.request_msg_id,
        )
        if not states or states[0].request is None:
            raise ChatroomRelayUnprocessableError(
                "RelayRequestNotFound",
                f"{body.request_msg_id} in {body.origin_project}/{body.origin_thread} "
                "is not a valid open request",
                details={"invalid": states[0].invalid if states else None},
            )
        return states[0]

    first = await _state(relay_open_api.clock())
    assert first.request is not None
    await take_project_locks(session, {body.origin_project, first.request.project})
    await take_global_lock(session)
    now = relay_open_api.clock()
    state = await _state(now)
    assert state.request is not None
    if state.request.sha256() != body.request_sha256:
        raise ChatroomRelayStateError(
            "RelayRequestShaMismatch",
            "the request text is not the one the card showed",
            details={"request_sha256": state.request.sha256()},
        )
    if state.status in ("approved", "rejected"):
        raise _already_decided(state.decided_by)
    if state.status == "withdrawn":
        raise ChatroomRelayStateError("RelayRequestWithdrawn", "the request was withdrawn")
    if state.status == "expired":
        raise ChatroomRelayStateError("RelayRequestExpired", "the request has expired")
    try:
        integrity_svc.assert_thread_writable(origin)
    except ChatroomThreadResolvedError as exc:
        raise ChatroomRelayStateError(
            "RelayOriginTerminal",
            f"origin thread '{body.origin_thread}' is {origin.status}",
            details={"status": origin.status},
        ) from exc
    return origin, state, now


async def _report(
    session: AsyncSession,
    *,
    origin: Thread,
    body: RelayOpenDecisionRequest,
    content: str,
    relay_origin: dict[str, Any],
) -> str:
    msg, _ = await messages_api.post_message_in_session(
        session,
        project=body.origin_project,
        thread=origin,
        msg_type="report",
        author=DECIDER_AUTHOR,
        content=content,
        reply_to=body.request_msg_id,
        references_threads=[],
        role=None,
        next_participant=None,
        disposition=None,
        closes_thread=None,
        embodiment=None,
        authenticated_principal=body.authenticated_principal,
        relay_origin=relay_origin,
    )
    return msg.msg_id


def _key(body: RelayOpenDecisionRequest) -> dict[str, Any]:
    return {
        "origin_project": body.origin_project,
        "origin_thread": body.origin_thread,
        "request_msg_id": body.request_msg_id,
    }


async def _lost_race(session: AsyncSession, body: RelayOpenDecisionRequest, exc: Exception):  # type: ignore[no-untyped-def]
    if DECISION_INDEX not in str(getattr(exc, "orig", exc)):
        raise exc
    await session.rollback()
    async with session.begin():
        row = await decision_row(session, **_key(body))
    raise _already_decided((row[1], row[2]) if row else None) from exc


@router.post(
    "/approve",
    status_code=status.HTTP_201_CREATED,
    response_model=RelayOpenDecisionResponse,
    summary="Approve a cross-project open request (UDS only, tailnet principal)",
)
async def approve(
    body: RelayOpenDecisionRequest, session: SessionDep, settings: SettingsFromApp
) -> RelayOpenDecisionResponse:
    _check_decider(body, settings)
    try:
        async with session.begin():
            origin, state, now = await _locked_request(session, body, settings)
            req = state.request
            assert req is not None
            dest_has_threads = await session.scalar(
                select(Thread.thread_id).where(Thread.project == req.project).limit(1)
            )
            if dest_has_threads is None:
                raise ChatroomRelayStateError(
                    "RelayOpenProjectNotFound",
                    f"project '{req.project}' has no threads",
                    details={"project": req.project},
                )
            if await session.get(Thread, (req.project, req.thread_id)) is not None:
                raise ChatroomRelayStateError(
                    "ThreadExists",
                    f"thread '{req.thread_id}' already exists in '{req.project}'",
                    details={"project": req.project, "thread_id": req.thread_id},
                )
            header = build_open_header(
                project=body.origin_project,
                origin=body.origin_thread,
                head_msg_id=body.request_msg_id,
                persona=state.author,
                via="approved",
            )
            relay_origin = {
                "kind": KIND_APPROVED,
                **_key(body),
                "project": req.project,
                "thread_id": req.thread_id,
                "persona": state.author,
            }
            msg_id = await allocate_next_msg_id(session, req.project)
            session.add(
                Thread(
                    project=req.project,
                    thread_id=req.thread_id,
                    title=req.title,
                    owner=state.author,
                    status="active",
                    created_at=now,
                    created_by_msg=msg_id,
                    resolved_by_msg=None,
                    affects_threads=[],
                    tags=[RELAY_OPENED_TAG],
                    last_msg_num=parse_msg_id(msg_id),
                )
            )
            await session.flush()
            session.add(
                Message(
                    project=req.project,
                    msg_id=msg_id,
                    thread_id=req.thread_id,
                    author=state.author,
                    timestamp=now,
                    commit_ref=None,
                    type="propose",
                    # Byte-exact after the header (v1 §2).
                    content=f"{header}\n{req.content}",
                    reply_to=None,
                    references_threads=[],
                    related_tasks=[],
                    closes_thread=None,
                    tags=[RELAY_OPENED_TAG],
                    embodiment=None,
                    role="proposer",
                    next_participant=None,
                    authenticated_principal=body.authenticated_principal,
                    relay_origin=relay_origin,
                )
            )
            session.add(
                ChatroomEvent(
                    project=req.project,
                    timestamp=now,
                    actor=state.author,
                    action="open_thread",
                    thread_id=req.thread_id,
                    msg_id=msg_id,
                    details={"relay_origin": relay_origin},
                )
            )
            await session.flush()
            await read_cursor_svc.advance_after_post(
                session,
                project=req.project,
                thread_id=req.thread_id,
                author=state.author,
                msg_id=msg_id,
            )
            report_msg_id = await _report(
                session,
                origin=origin,
                body=body,
                content=f"起票: {req.project}/{req.thread_id}",
                relay_origin={
                    "kind": KIND_APPROVED_REPORT,
                    **_key(body),
                    "project": req.project,
                    "thread_id": req.thread_id,
                },
            )
    except IntegrityError as exc:
        await _lost_race(session, body, exc)
        raise
    return RelayOpenDecisionResponse(
        decision="approved",
        report_msg_id=report_msg_id,
        project=req.project,
        thread_id=req.thread_id,
        msg_id=msg_id,
    )


@router.post(
    "/reject",
    status_code=status.HTTP_201_CREATED,
    response_model=RelayOpenDecisionResponse,
    summary="Reject a cross-project open request (UDS only, tailnet principal)",
)
async def reject(
    body: RelayOpenDecisionRequest, session: SessionDep, settings: SettingsFromApp
) -> RelayOpenDecisionResponse:
    _check_decider(body, settings)
    try:
        async with session.begin():
            origin, _state, _now = await _locked_request(session, body, settings)
            report_msg_id = await _report(
                session,
                origin=origin,
                body=body,
                content=f"却下: {body.request_msg_id}",
                relay_origin={"kind": KIND_REJECTED, **_key(body)},
            )
    except IntegrityError as exc:
        await _lost_race(session, body, exc)
        raise
    return RelayOpenDecisionResponse(decision="rejected", report_msg_id=report_msg_id)


class OpenRequestView(BaseModel):
    msg_id: str
    author: str
    timestamp: datetime
    status: str
    invalid: str | None
    request: dict[str, str] | None
    request_sha256: str | None
    decided_by: list[str] | None
    later_posts: int


class OpenRequestListResponse(BaseModel):
    project: str
    thread_id: str
    requests: list[OpenRequestView]


@read_router.get("", response_model=OpenRequestListResponse)
async def list_open_requests(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    session: SessionDep,
    settings: SettingsFromApp,
    status_filter: str | None = Query(default=None, alias="status"),
) -> OpenRequestListResponse:
    """Every open-request marker in the thread with its derived state (read-only).

    Uses the app's settings, the same source as approve/reject, so the card
    and the decision routes judge expiry with one TTL.
    """
    async with session.begin():
        await integrity_svc.fetch_thread_or_raise(session, project=project, thread_id=thread_id)
        states = await request_states(
            session,
            project=project,
            thread_id=thread_id,
            now=relay_open_api.clock(),
            ttl=timedelta(days=settings.relay_open_request_ttl_days),
        )
    views = [
        OpenRequestView(
            msg_id=s.msg_id,
            author=s.author,
            timestamp=s.timestamp,
            status=s.status,
            invalid=s.invalid,
            request=(
                {k: getattr(s.request, k) for k in ("project", "thread_id", "title", "content")}
                if s.request
                else None
            ),
            request_sha256=s.request.sha256() if s.request else None,
            decided_by=list(s.decided_by) if s.decided_by else None,
            later_posts=s.later_posts,
        )
        for s in states
        if status_filter is None or s.status == status_filter
    ]
    return OpenRequestListResponse(project=project, thread_id=thread_id, requests=views)
