"""Schemas for the per-identity read cursor endpoints.

Two endpoints land here:
- ``POST /v1/projects/{project}/threads/{thread_id}/read``
  (``MarkReadRequest`` / ``MarkReadResponse``)
- ``GET /v1/projects/{project}/unread``
  (``UnreadThreadItem`` / ``UnreadListResponse``)
- ``POST /v1/projects/{project}/read-all``
  (``ReadAllRequest`` / ``ReadAllResponse``)
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MarkReadRequest(BaseModel):
    """POST /threads/{tid}/read body.

    ``up_to_msg_id`` is optional. When omitted (or empty), the cursor
    advances to the thread's current latest msg -- the catch-up case.
    Pass an explicit msg_id to record an intermediate read position
    (e.g. for a tool that wants to bookmark "I read up to here").
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    identity_name: str = Field(min_length=1, max_length=200)
    # Pydantic strips whitespace by config; an empty string after strip
    # is treated as "advance to latest" by the route. We keep this as
    # Optional[str] (rather than rejecting empty) so the adapter on the
    # other side can hand-write ``up_to_msg_id=""`` for advance-to-latest
    # without serializing a JSON ``null``.
    up_to_msg_id: str | None = None
    # Ranged read (T-conclair-read-advance-none-and-ranged-mark-read v0.1
    # B-1): the first msg of the range the reader was shown, ``up_to_msg_id``
    # being its last. Omitted -> the pre-existing behaviour. Supplied -> both
    # ids must be in this thread, ``up_to_msg_id`` must be non-empty and
    # ``seen_from <= up_to``; the cursor then moves only when the range joins
    # it, i.e. this thread has no msg after the cursor and before
    # ``seen_from_msg_id`` (else ``skipped="gap"``). That the range itself has
    # no hole is the caller's to establish (Magickit, msg-3094 Obj-6-5 (2)).
    seen_from_msg_id: str | None = None


class MarkReadResponse(BaseModel):
    """POST /threads/{tid}/read response.

    ``advanced`` is True when the cursor moved forward (UPSERT + audit
    event happened). It's False on the monotonic-no-op: the request
    pointed at the current cursor or earlier, the row was not touched,
    no audit event was emitted. The response always reflects the
    *current* cursor state, not the requested value.

    ``skipped`` is ``"gap"`` when a ranged read (``seen_from_msg_id``) did
    not join the cursor, so nothing was written; ``None`` otherwise, which
    lets a caller tell "not joined" from "already read". Only that case can
    answer with no cursor at all, so ``last_read_msg_id`` / ``updated_at``
    are ``None`` exactly when the identity has no cursor row for the thread
    and a ranged read was skipped. All three are additive: a request without
    ``seen_from_msg_id`` gets the same response as before.
    """

    model_config = ConfigDict(from_attributes=True)

    project: str
    identity_name: str
    thread_id: str
    last_read_msg_id: str | None
    updated_at: datetime | None
    advanced: bool
    skipped: Literal["gap"] | None = None


class UnreadThreadItem(BaseModel):
    """One row of the inbox response.

    ``last_read_msg_id`` is ``None`` when this identity has never
    mark_read'd the thread -- the cursor row simply does not exist yet.
    ``unread_count`` in that case is the full size of the thread.
    """

    model_config = ConfigDict(from_attributes=True)

    thread_id: str
    title: str
    status: str
    owner: str
    latest_msg_id: str
    last_read_msg_id: str | None
    unread_count: int


class UnreadListResponse(BaseModel):
    """GET /unread paginated response.

    Sort order: ``unread_count DESC``, then newest msg first (the
    thread's max msg_id), then ``thread.created_at DESC``. The inbox
    surfaces the thread with the most new activity first, and breaks
    ties by when the thread was last *posted to* rather than when it
    was created.
    """

    items: list[UnreadThreadItem]
    total: int
    limit: int
    offset: int


class ReadAllRequest(BaseModel):
    """POST /read-all body (T-identity-required-and-auto-read-cursor D-4).

    ``identity_name`` is required: the route is new, so no existing caller
    relies on omitting it, and "read everything for nobody" means nothing.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    identity_name: str = Field(min_length=1, max_length=200)


class ReadAllResponse(BaseModel):
    """POST /read-all response.

    ``threads_seen`` -- threads of the project that have a msg, in the
    statement's snapshot. ``advanced`` -- cursors that actually moved (a
    re-run answers 0). ``skipped`` is ``"unknown"`` when the identity is not
    in the registry copy: nothing is written then, so a mistyped name gets
    no cursor rows, and the caller can tell "nothing to do" from "not done".
    """

    project: str
    identity_name: str
    threads_seen: int
    advanced: int
    skipped: Literal["unknown"] | None = None
