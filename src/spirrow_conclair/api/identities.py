"""Identity registry copy and identity-warning counters.

PUT /v1/identities         -- replace the copy (Magickit pushes; v4 §1).
GET /v1/identities         -- read the copy and its generation.
GET /v1/identity-warnings  -- the warn-period counters (v2 §2).

Design: T-identity-required-and-auto-read-cursor v2 (msg-064), v3 (msg-066),
v4 (msg-068). Conclair never calls Magickit for the registry; the sender
contract (one serial sender, persisted generation, same generation = same
list, resend at start / after a change / every 10 min) belongs to
spirrow-magickit T-chatroom-ops-pass-identity.

Order inside ``PUT``:

1. Validate the request (schema: ``generation >= 1``, non-empty ``names``;
   here: every name matches ``IDENTIFIER_RE``). 422 before any read.
2. Lock the singleton meta row ``id = 1`` FOR UPDATE. Absent -> 500, not
   recreated (migration 0015 owns it).
3. ``services.identity.decide_registry_put`` on the values read under the
   lock; write in the same transaction for ``initial`` / ``advance``.

Two PUTs therefore run one after the other on the meta row lock, and the
larger generation is what remains.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.postgresql import aggregate_order_by

from spirrow_conclair.api.relay import IDENTIFIER_RE
from spirrow_conclair.db import SessionDep
from spirrow_conclair.exceptions import (
    ChatroomIdentityNameInvalidError,
    ChatroomRegistryGenerationConflictError,
    ChatroomRegistryMetaMissingError,
)
from spirrow_conclair.models import (
    ChatroomIdentity,
    IdentityRegistryMeta,
    IdentityWarning,
)
from spirrow_conclair.schemas.identity import (
    IdentityRegistryView,
    IdentityWarningItem,
    IdentityWarningListResponse,
    PutIdentitiesRequest,
    PutIdentitiesResponse,
)
from spirrow_conclair.services.identity import decide_registry_put, names_sha256

router = APIRouter(prefix="/v1", tags=["identities"])

REGISTRY_META_ID = 1


def check_names(names: list[str]) -> None:
    """Refuse names that are not a single ``IDENTIFIER_RE`` token (422).

    ``fullmatch`` plus an explicit CR / LF check, as in
    ``api.relay.check_identifiers``.
    """
    bad = [
        i
        for i, name in enumerate(names)
        if "\r" in name or "\n" in name or IDENTIFIER_RE.fullmatch(name) is None
    ]
    if bad:
        raise ChatroomIdentityNameInvalidError(
            f"registry names not representable at positions {bad}",
            details={"indexes": bad},
        )


@router.put(
    "/identities",
    response_model=PutIdentitiesResponse,
    summary="Replace the identity registry copy (generation-ordered, Magickit only)",
)
async def put_identities(
    body: PutIdentitiesRequest, session: SessionDep
) -> PutIdentitiesResponse:
    check_names(body.names)
    names = sorted(set(body.names))
    sha = names_sha256(names)
    now = datetime.now(UTC)

    async with session.begin():
        # The one row lock of this file: ``chatroom_identity_registry_meta``,
        # registered in tests/unit/test_row_lock_is_at_the_choke_point.py
        # ``_EXPECTED_LOCK_SITES``. ``populate_existing`` makes the decision run
        # on the locked, committed row.
        meta = await session.get(
            IdentityRegistryMeta,
            REGISTRY_META_ID,
            with_for_update=True,
            populate_existing=True,
        )
        if meta is None:
            raise ChatroomRegistryMetaMissingError(
                "identity registry meta row (id = 1) is missing; "
                "it is created by migration 0015 and is not recreated here",
            )
        decision = decide_registry_put(
            stored_generation=meta.generation,
            stored_sha256=meta.names_sha256,
            generation=body.generation,
            sha256=sha,
        )
        if decision == "conflict":
            raise ChatroomRegistryGenerationConflictError(
                f"generation {body.generation} is already stored with other names",
                details={
                    "generation": body.generation,
                    "stored_generation": meta.generation,
                },
            )
        if decision in ("stale", "resend"):
            count = await session.scalar(
                select(func.count()).select_from(ChatroomIdentity)
            ) or 0
            stored = meta.generation
            # decide_registry_put returns "stale"/"resend" only when a generation
            # is stored: tests/unit/test_identity_registry.py::
            # test_null_stored_generation_is_always_initial
            assert stored is not None
            return PutIdentitiesResponse(applied=False, generation=stored, count=count)

        # "initial" / "advance": replace the whole set, in this transaction.
        await session.execute(delete(ChatroomIdentity))
        await session.execute(
            insert(ChatroomIdentity), [{"name": n} for n in names]
        )
        meta.generation = body.generation
        meta.names_sha256 = sha
        meta.synced_at = now

    return PutIdentitiesResponse(
        applied=True, generation=body.generation, count=len(names)
    )


@router.get(
    "/identities",
    response_model=IdentityRegistryView,
    summary="The identity registry copy and its generation",
)
async def get_identities(session: SessionDep) -> IdentityRegistryView:
    # One statement, so the meta row and the names come from one READ
    # COMMITTED snapshot: two reads could pair generation N with the names a
    # PUT committed in between as N+1. Pinned by
    # tests/integration/test_api_identities.py::
    # test_get_reads_meta_and_names_from_one_statement.
    names_agg = (
        select(
            func.array_agg(aggregate_order_by(ChatroomIdentity.name, ChatroomIdentity.name))
        )
        .scalar_subquery()
    )
    row = (
        await session.execute(
            select(
                IdentityRegistryMeta.generation,
                IdentityRegistryMeta.names_sha256,
                IdentityRegistryMeta.synced_at,
                names_agg.label("names"),
            ).where(IdentityRegistryMeta.id == REGISTRY_META_ID)
        )
    ).one_or_none()
    if row is None:
        raise ChatroomRegistryMetaMissingError(
            "identity registry meta row (id = 1) is missing",
        )
    return IdentityRegistryView(
        generation=row.generation,
        names_sha256=row.names_sha256,
        synced_at=row.synced_at,
        names=list(row.names or []),
    )


@router.get(
    "/identity-warnings",
    response_model=IdentityWarningListResponse,
    summary="Warn-period counters of chatroom calls with a missing / unknown identity",
)
async def list_identity_warnings(
    session: SessionDep,
    since: Annotated[date | None, Query(description="Inclusive UTC day")] = None,
    route: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
) -> IdentityWarningListResponse:
    q = select(IdentityWarning)
    if since is not None:
        q = q.where(IdentityWarning.day >= since)
    if route is not None:
        q = q.where(IdentityWarning.route == route)
    rows = (
        await session.scalars(
            q.order_by(
                IdentityWarning.day.desc(),
                IdentityWarning.route,
                IdentityWarning.reason,
                IdentityWarning.identity,
            )
        )
    ).all()
    items = [IdentityWarningItem.model_validate(r) for r in rows]
    return IdentityWarningListResponse(
        items=items, total_count=sum(i.count for i in items)
    )
