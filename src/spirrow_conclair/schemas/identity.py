"""Schemas for the identity registry copy and the identity-warning counters.

T-identity-required-and-auto-read-cursor v2 §1-§2 (msg-064), v3 (msg-066),
v4 (msg-068).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr


class PutIdentitiesRequest(BaseModel):
    """The whole registry, replacing the copy (v4 §1).

    ``generation`` is Magickit's persisted registry version, bumped in the
    same transaction as every identity change; never a send time (v3, msg-065
    Obj-2-1). One generation names one list. ``names`` is read as a set:
    order and repeats do not matter (``services.identity.names_sha256``).

    An empty ``names`` and ``generation < 1`` are refused (422) here, before
    any read; a name outside ``IDENTIFIER_RE`` is refused (422) by the route.
    """

    model_config = ConfigDict(extra="forbid")

    generation: StrictInt = Field(ge=1)
    names: list[StrictStr] = Field(min_length=1)


class PutIdentitiesResponse(BaseModel):
    #: ``False`` for a stale or repeated generation: nothing was changed.
    applied: bool
    #: The generation stored after this request.
    generation: int
    count: int


class IdentityRegistryView(BaseModel):
    """``GET /v1/identities``: the copy as stored. ``generation`` is ``null``
    until the first sync -- one of the conditions for proposing ``enforce``
    (v3 §1)."""

    generation: int | None
    names_sha256: str | None
    synced_at: datetime | None
    names: list[str]


class IdentityWarningItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    route: str
    reason: Literal["missing", "unknown"]
    #: ``""`` when ``reason = missing``.
    identity: str
    count: int


class IdentityWarningListResponse(BaseModel):
    items: list[IdentityWarningItem]
    #: Sum of ``count`` over ``items``.
    total_count: int
