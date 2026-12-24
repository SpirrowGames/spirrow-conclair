"""Stage-2 open requests: where a request stands (T-chatroom-relay-open-thread v2).

A request's state is derived, never stored (v1 §2): from the request msg
itself, the decision rows (``relay_origin.kind`` ``approved-open`` /
``open-rejected``, one per request by migration 0019's index), the author's
later withdraw markers, and the request's age. ``GET open-requests`` and the
approve / reject routes read it through the same functions, so the card and
the decision never disagree about what a request is.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models import Message
from spirrow_conclair.services.open_request import (
    OpenRequest,
    parse_open_request,
    withdrawn_msg_ids,
)
from spirrow_conclair.services.relay_policy import RELAY_PERSONAS
from spirrow_conclair.services.thread_rollup import msg_num_expr

KIND_APPROVED = "approved-open"
KIND_REJECTED = "open-rejected"
KIND_APPROVED_REPORT = "approved-open-report"
DECISION_KINDS = (KIND_APPROVED, KIND_REJECTED)


@dataclass(frozen=True)
class RequestState:
    msg_id: str
    author: str
    timestamp: datetime
    request: OpenRequest | None
    invalid: str | None
    status: str  # pending / approved / rejected / withdrawn / expired / invalid
    decided_by: tuple[str, str] | None  # (project, msg_id) of the decision row
    later_posts: int


def eligible(msg: Message) -> str | None:
    """Why ``msg`` cannot carry a request, or ``None`` (v1 §2 conditions)."""
    if msg.relay_origin is not None:
        return "relay_written"
    if msg.author not in RELAY_PERSONAS:
        return "author_not_allowed"
    if msg.role != "proposer":
        return "role_not_proposer"
    return None


async def decision_row(
    session: AsyncSession, *, origin_project: str, origin_thread: str, request_msg_id: str
) -> tuple[str, str, str] | None:
    """(kind, project, msg_id) of the request's decision, if any."""
    row = (
        await session.execute(
            select(Message.relay_origin["kind"].astext, Message.project, Message.msg_id).where(
                Message.relay_origin["kind"].astext.in_(DECISION_KINDS),
                Message.relay_origin["origin_project"].astext == origin_project,
                Message.relay_origin["origin_thread"].astext == origin_thread,
                Message.relay_origin["request_msg_id"].astext == request_msg_id,
            )
        )
    ).first()
    return (row[0], row[1], row[2]) if row else None


def _state_of(
    msg: Message,
    project: str,
    later_posts: int,
    withdrawn: set[tuple[str, str]],
    decided: tuple[str, str, str] | None,
    now: datetime,
    ttl: timedelta,
) -> RequestState | None:
    parsed = parse_open_request(msg.content, origin_project=project)
    if parsed.request is None and parsed.invalid is None:
        return None
    invalid = parsed.invalid or eligible(msg)
    if invalid is not None:
        status = "invalid"
    elif decided is not None:
        status = "approved" if decided[0] == KIND_APPROVED else "rejected"
    elif (msg.author, msg.msg_id) in withdrawn:
        status = "withdrawn"
    elif msg.timestamp + ttl <= now:
        status = "expired"
    else:
        status = "pending"
    return RequestState(
        msg_id=msg.msg_id,
        author=msg.author,
        timestamp=msg.timestamp,
        request=parsed.request if invalid is None else None,
        invalid=invalid,
        status=status,
        decided_by=(decided[1], decided[2]) if decided else None,
        later_posts=later_posts,
    )


async def request_states(
    session: AsyncSession,
    *,
    project: str,
    thread_id: str,
    now: datetime,
    ttl: timedelta,
    only_msg_id: str | None = None,
) -> list[RequestState]:
    """Every msg in the origin that carries a request marker, oldest first."""
    msgs = (
        await session.scalars(
            select(Message)
            .where(Message.project == project, Message.thread_id == thread_id)
            .order_by(msg_num_expr())
        )
    ).all()
    # One decision query for the whole origin (the 0019 index keeps at most
    # one row per request), and one reverse pass that accumulates what lies
    # after each msg: later posts and (author, withdrawn msg-id) pairs.
    decisions: dict[str, tuple[str, str, str]] = {}
    rows = await session.execute(
        select(
            Message.relay_origin["request_msg_id"].astext,
            Message.relay_origin["kind"].astext,
            Message.project,
            Message.msg_id,
        ).where(
            Message.relay_origin["kind"].astext.in_(DECISION_KINDS),
            Message.relay_origin["origin_project"].astext == project,
            Message.relay_origin["origin_thread"].astext == thread_id,
        )
    )
    for request_msg_id, kind, d_project, d_msg_id in rows:
        decisions[request_msg_id] = (kind, d_project, d_msg_id)

    out: list[RequestState] = []
    later_posts = 0
    withdrawn: set[tuple[str, str]] = set()
    for msg in reversed(msgs):
        if only_msg_id is None or msg.msg_id == only_msg_id:
            state = _state_of(
                msg, project, later_posts, withdrawn, decisions.get(msg.msg_id), now, ttl
            )
            if state is not None:
                out.append(state)
        if msg.relay_origin is None:
            later_posts += 1
            withdrawn.update((msg.author, w) for w in withdrawn_msg_ids(msg.content))
    out.reverse()
    return out


__all__ = [
    "DECISION_KINDS",
    "KIND_APPROVED",
    "KIND_APPROVED_REPORT",
    "KIND_REJECTED",
    "RequestState",
    "decision_row",
    "eligible",
    "request_states",
]
