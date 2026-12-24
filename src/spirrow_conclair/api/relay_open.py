"""Relay open, stage 1: open a thread in the origin's project on a persona's turn.

``POST /v1/projects/{project}/threads/{thread_id}/relay-open`` -- mounted on
the UDS principal app only (``principal_app``), never on the TCP app.

Design: spirrow-magickit/T-chatroom-relay-open-thread v1 §1 (msg-2307) as
revised by v2 (msg-2309: owner = persona, Obj-1-3 ForbiddenHandoff, Obj-1-4
single transaction and lock order, Obj-1-5 exact duplicate key). Routed to
this repository by spirrow-conclair/T-conclair-relay-open-thread (msg-287).

One transaction, locks in this order (v2 Obj-1-4): origin row
(``lock_thread``) -> project advisory lock -> global relay-open lock. The
project lock is the same key ``allocate_next_msg_id`` takes, so taking it
here first only moves it earlier; the global lock is a fixed key taken last.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.api import messages as messages_api
from spirrow_conclair.api.relay import (
    RELAY_MARKER,
    RELAY_PERSONAS,
    ProjectPath,
    SettingsFromApp,
    ThreadIdPath,
    check_identifiers,
)
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import (
    ChatroomRelayHeaderError,
    ChatroomRelayPermissionError,
    ChatroomRelayStateError,
    ChatroomRelayUnprocessableError,
    ChatroomThreadResolvedError,
)
from spirrow_conclair.models import ChatroomEvent, Message, Thread
from spirrow_conclair.schemas.reserved_tags import RELAY_OPENED_TAG
from spirrow_conclair.schemas.uds import RelayOpenRequest, RelayOpenResponse
from spirrow_conclair.services import integrity as integrity_svc
from spirrow_conclair.services import read_cursor as read_cursor_svc
from spirrow_conclair.services import relay_open as relay_open_svc
from spirrow_conclair.services.identity import ViaHttp, note_identity
from spirrow_conclair.services.msg_id_allocator import allocate_next_msg_id, parse_msg_id
from spirrow_conclair.services.thread_rollup import msg_num_expr

router = APIRouter(
    prefix="/v1/projects/{project}/threads/{thread_id}/relay-open",
    tags=["relay"],
)

RELAY_KIND_OPEN = "open"
RELAY_KIND_OPEN_REPORT = "open-report"
TITLE_MAX = 200
#: Fixed key of the global relay-open lock (taken after the project lock).
GLOBAL_LOCK_KEY = "spirrow-conclair:relay-open:global"
WINDOW = timedelta(hours=24)


def build_open_header(
    *, project: str, origin: str, head_msg_id: str, persona: str, via: str | None = None
) -> str:
    """The one-line relay-open header. Raises (500) rather than return two lines."""
    suffix = f" via={via}" if via else ""
    header = (
        f"<!-- mindwire:relay-open v1 origin={project}/{origin} "
        f"head={head_msg_id} persona={persona}{suffix} -->"
    )
    if "\n" in header or "\r" in header:
        raise ChatroomRelayHeaderError(
            "RelayHeaderNotRepresentable",
            "relay-open header is not a single line; nothing was stored",
        )
    return header


def check_title_and_content(title: str, content: str) -> None:
    if not title or len(title) > TITLE_MAX or "\r" in title or "\n" in title:
        raise ChatroomRelayUnprocessableError(
            "RelayIdentifierNotRepresentable",
            f"title must be 1..{TITLE_MAX} chars on one line",
            details={"fields": ["title"]},
        )
    for name, value in (("title", title), ("content", content)):
        if not _text_ok(value):
            raise ChatroomRelayUnprocessableError(
                "RelayIdentifierNotRepresentable",
                f"{name} contains NUL or text that is not valid Unicode",
                details={"fields": [name]},
            )
        if RELAY_MARKER in value.lower():
            raise ChatroomRelayUnprocessableError(
                "RelayMarkerInBody",
                f"{name} must not contain '{RELAY_MARKER}'; the server writes the header",
                details={"fields": [name]},
            )


def clock() -> datetime:
    """Server time, module-level so tests can advance it.

    The helper itself has no locking requirement (the read-only listing calls
    it freely). The write routes read it for their authoritative checks only
    after every lock is held: stage 1 after the global lock (pinned by
    ``tests/integration/test_relay_open.py::
    test_window_crossed_during_lock_wait_admits_with_post_lock_time``), stage 2
    likewise (``tests/integration/test_relay_open_stage2.py::
    test_request_expiring_during_lock_wait_is_refused``).
    """
    return datetime.now(UTC)


def _text_ok(value: str) -> bool:
    """No NUL (PostgreSQL text cannot store it) and UTF-8 encodable (no lone surrogates)."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


async def take_project_locks(session: AsyncSession, projects: set[str]) -> None:
    """Project advisory locks in ascending project name (v2 Obj-1-4 step 2)."""
    for name in sorted(projects):
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:project))"), {"project": name}
        )


async def take_global_lock(session: AsyncSession) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": GLOBAL_LOCK_KEY}
    )


async def _count_opens(
    session: AsyncSession, *, since: datetime, origin: tuple[str, str] | None
) -> list[datetime]:
    """Stage-1 open timestamps since ``since``, oldest first."""
    query = (
        select(Message.timestamp)
        .where(
            Message.relay_origin["kind"].astext == RELAY_KIND_OPEN,
            Message.timestamp > since,
        )
        .order_by(Message.timestamp)
    )
    if origin is not None:
        query = query.where(
            Message.relay_origin["project"].astext == origin[0],
            Message.relay_origin["thread_id"].astext == origin[1],
        )
    return list((await session.execute(query)).scalars())


def next_free_at(stamps: list[datetime], limit: int) -> datetime | None:
    """When a slot frees: after ``used - limit + 1`` opens leave the window.

    Pinned by ``tests/unit/test_relay_open_limits.py::test_next_free_at_after_limit_reduction``.
    """
    if limit <= 0 or len(stamps) < limit:
        return None
    return stamps[len(stamps) - limit] + WINDOW


async def check_limits(
    session: AsyncSession,
    *,
    now: datetime,
    project: str,
    origin_id: str,
    per_origin: int,
    global_limit: int,
) -> None:
    """Rolling-24h limits; 0 stops every open (v1 §1-6, kept by v2)."""
    since = now - WINDOW
    for scope, limit, origin in (
        ("per_origin", per_origin, (project, origin_id)),
        ("global", global_limit, None),
    ):
        stamps = await _count_opens(session, since=since, origin=origin)
        used = len(stamps)
        if used >= limit:
            free_at = next_free_at(stamps, limit)
            raise ChatroomRelayStateError(
                "RelayOpenRateLimited",
                f"relay-open {scope} limit reached ({used}/{limit} in 24h)",
                details={
                    "scope": scope,
                    "limit": limit,
                    "used": used,
                    "next_free_at": free_at.isoformat() if free_at else None,
                },
            )


async def insert_relay_opened_thread(
    session: AsyncSession,
    *,
    project: str,
    thread_id: str,
    title: str,
    persona: str,
    now: datetime,
    content: str,
    references_threads: list[str],
    authenticated_principal: str,
    relay_origin: dict[str, Any],
) -> str:
    """Write a relay-opened thread, its msg-001, the open event and the cursor.

    Shared by stage 1 and stage 2 so the opening-message invariants live in
    one place; authorisation and locking stay with each route. Returns the
    new msg-id.
    """
    msg_id = await allocate_next_msg_id(session, project)
    session.add(
        Thread(
            project=project,
            thread_id=thread_id,
            title=title,
            owner=persona,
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
            project=project,
            msg_id=msg_id,
            thread_id=thread_id,
            author=persona,
            timestamp=now,
            commit_ref=None,
            type="propose",
            content=content,
            reply_to=None,
            references_threads=references_threads,
            related_tasks=[],
            closes_thread=None,
            tags=[RELAY_OPENED_TAG],
            embodiment=None,
            role="proposer",
            next_participant=None,
            authenticated_principal=authenticated_principal,
            relay_origin=relay_origin,
        )
    )
    session.add(
        ChatroomEvent(
            project=project,
            timestamp=now,
            actor=persona,
            action="open_thread",
            thread_id=thread_id,
            msg_id=msg_id,
            details={"relay_origin": relay_origin},
        )
    )
    await session.flush()
    await read_cursor_svc.advance_after_post(
        session, project=project, thread_id=thread_id, author=persona, msg_id=msg_id
    )
    return msg_id


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=RelayOpenResponse,
    summary="Open a thread in the origin's project on a persona's turn (UDS only)",
)
async def relay_open(
    project: ProjectPath,
    thread_id: ThreadIdPath,
    body: RelayOpenRequest,
    session: SessionDep,
    settings: SettingsFromApp,
    via_http: ViaHttp = False,
) -> RelayOpenResponse:
    if via_http:
        await note_identity(session, route="uds:relay_open", identity=body.persona)
    origin_id = thread_id
    check_identifiers(
        project=project,
        origin=origin_id,
        target_project=body.project,
        thread_id=body.thread_id,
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
    if not relay_principal or body.authenticated_principal != relay_principal:
        raise ChatroomRelayPermissionError(
            "RelayPrincipalNotAllowed", "this principal may not relay"
        )
    if body.project != project:
        raise ChatroomRelayPermissionError(
            "RelayOpenCrossProject",
            "stage 1 opens only in the origin's project",
            details={"origin_project": project, "project": body.project},
        )
    check_title_and_content(body.title, body.content)
    via = relay_open_svc.forbidden_handoff_via(None, body.content)
    if via is not None:
        relay_open_svc.raise_forbidden_handoff(via, project=project, thread_id=body.thread_id)
    header = build_open_header(
        project=project, origin=origin_id, head_msg_id=body.head_msg_id, persona=body.persona
    )
    relay_origin: dict[str, Any] = {
        "kind": RELAY_KIND_OPEN,
        "project": project,
        "thread_id": origin_id,
        "head_msg_id": body.head_msg_id,
        "persona": body.persona,
    }
    async with session.begin():
        origin = await integrity_svc.fetch_thread_or_raise(
            session, project=project, thread_id=origin_id
        )
        # 1. origin row.
        await messages_api.lock_thread(session, origin)
        # 2. project advisory lock(s), ascending name. 3. global lock.
        await take_project_locks(session, {project})
        await take_global_lock(session)
        # Clock read after every lock is held: the rolling window and the
        # stored timestamp both reflect when this open was serialised.
        now = clock()

        try:
            integrity_svc.assert_thread_writable(origin)
        except ChatroomThreadResolvedError as exc:
            raise ChatroomRelayStateError(
                "RelayOriginTerminal",
                f"origin thread '{origin_id}' is {origin.status}",
                details={"status": origin.status},
            ) from exc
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
        if head.next_participant != body.persona:
            raise ChatroomRelayStateError(
                "RelayNotYourTurn",
                f"head {head.msg_id} does not hand the turn to '{body.persona}'",
                details={"next_participant": head.next_participant},
            )
        # Depth 1: read from the server-only column, never the tag.
        if await relay_open_svc.is_relay_opened(session, origin):
            raise ChatroomRelayPermissionError(
                "RelayOpenDepthExceeded",
                f"'{origin_id}' was itself opened by the relay",
            )

        existing = await session.get(Thread, (project, body.thread_id))
        if existing is not None:
            first = await session.scalar(
                select(Message.relay_origin).where(
                    Message.project == project, Message.msg_id == existing.created_by_msg
                )
            )
            if first == relay_origin:
                raise ChatroomRelayStateError(
                    "RelayDuplicate",
                    "this head has already opened this thread",
                    details={"thread_id": body.thread_id},
                )
            raise ChatroomRelayStateError(
                "ThreadExists",
                f"thread '{body.thread_id}' already exists in '{project}'",
                details={"thread_id": body.thread_id},
            )

        await check_limits(
            session,
            now=now,
            project=project,
            origin_id=origin_id,
            per_origin=settings.relay_open_per_origin_24h,
            global_limit=settings.relay_open_global_24h,
        )

        msg_id = await insert_relay_opened_thread(
            session,
            project=project,
            thread_id=body.thread_id,
            title=body.title,
            persona=body.persona,
            now=now,
            content=f"{header}\n{body.content}",
            references_threads=[origin_id],
            authenticated_principal=body.authenticated_principal,
            relay_origin=relay_origin,
        )

        report, _ = await messages_api.post_message_in_session(
            session,
            project=project,
            thread=origin,
            msg_type="report",
            author=body.persona,
            content=f"起票: {body.thread_id}",
            references_threads=[body.thread_id],
            role=None,
            next_participant=None,
            disposition=None,
            closes_thread=None,
            embodiment=None,
            authenticated_principal=body.authenticated_principal,
            relay_origin={
                **relay_origin,
                "kind": RELAY_KIND_OPEN_REPORT,
                "opened_thread": body.thread_id,
            },
        )
        report_msg_id = report.msg_id

    return RelayOpenResponse(
        project=project,
        thread_id=body.thread_id,
        msg_id=msg_id,
        report_msg_id=report_msg_id,
        relay_origin=relay_origin,
    )
