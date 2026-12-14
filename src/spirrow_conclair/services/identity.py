"""Identity registry copy (PUT /v1/identities) and identity warnings.

Design: T-identity-required-and-auto-read-cursor v2 §1-§2 (msg-064), v3
(msg-066), v4 (msg-068). Approved ruling: msg-061 D-2 / D-5.

Two jobs, both deliberately small:

* ``decide_registry_put`` -- the pure branch table of ``PUT /v1/identities``
  (v4 §1 step 3). The route locks the singleton meta row first and then
  asks this function what to do with the stored values it read under the
  lock. Pinned by ``tests/unit/test_identity_registry.py``.
* ``note_identity`` -- while ``identity_enforcement = warn`` a chatroom call
  whose identity is missing or not in the copy still goes through; it is
  counted in ``identity_warnings`` instead. Those counts are what the switch
  to ``enforce`` is proposed on (v2 §2), so the recorder fails loudly rather
  than dropping a count.

The copy is a typo guard, not an authority (D-5): nothing here grants or
refuses anything.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models import ChatroomIdentity, IdentityWarning

RegistryDecision = Literal["initial", "stale", "resend", "conflict", "advance"]
WarningReason = Literal["missing", "unknown"]


def names_sha256(names: Iterable[str]) -> str:
    """sha256 of the name *set*: de-duplicated, sorted, joined with ``\\n``.

    A set, not a list: order and repeats in the request do not change which
    identities the copy holds, so they must not change the hash either (a
    re-sent list in another order is the same list). ``\\n`` cannot occur in
    a name -- the route refuses any name outside ``IDENTIFIER_RE`` first.
    """
    joined = "\n".join(sorted(set(names)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def decide_registry_put(
    *,
    stored_generation: int | None,
    stored_sha256: str | None,
    generation: int,
    sha256: str,
) -> RegistryDecision:
    """What ``PUT /v1/identities`` does, given the values read under the lock.

    * ``initial``  -- nothing stored yet (generation NULL): store.
    * ``stale``    -- incoming generation is older: change nothing.
    * ``resend``   -- same generation, same names: change nothing.
    * ``conflict`` -- same generation, different names: refuse (409).
    * ``advance``  -- newer generation: replace everything.

    The NULL test comes first (``is None``), so the ordering comparisons
    below never see a NULL (msg-067 Obj-3-1).
    """
    if stored_generation is None:
        return "initial"
    if generation < stored_generation:
        return "stale"
    if generation == stored_generation:
        return "resend" if sha256 == stored_sha256 else "conflict"
    return "advance"


def classify_identity(identity: str | None, *, registered: bool) -> WarningReason | None:
    """``missing`` for no identity (None or empty), ``unknown`` when not in the copy."""
    if not identity:
        return "missing"
    if not registered:
        return "unknown"
    return None


async def is_registered(session: AsyncSession, name: str) -> bool:
    found = await session.scalar(
        select(ChatroomIdentity.name).where(ChatroomIdentity.name == name)
    )
    return found is not None


async def note_identity(
    session: AsyncSession, *, route: str, identity: str | None
) -> WarningReason | None:
    """Count a missing / unknown identity for ``route``; return the reason.

    Runs in its own short transaction on the request's session, so call it
    before the route begins its own. The count is committed before the route
    does its work, so a call the route then refuses is still counted (pinned
    by ``tests/integration/test_api_identities.py::
    test_warning_counted_even_when_route_refuses``): an attempt without an
    identity is what the warn period exists to observe.

    Exact match against the copy, no normalisation (v2 §1). Until the first
    sync the copy is empty, so every named identity counts as ``unknown``
    (v1 §1: "最初の同期が済むまで、未登録の名前は「警告」として扱います").
    """
    async with session.begin():
        registered = bool(identity) and await is_registered(session, identity or "")
        reason = classify_identity(identity, registered=registered)
        if reason is not None:
            stmt = pg_insert(IdentityWarning).values(
                day=datetime.now(timezone.utc).date(),
                route=route,
                reason=reason,
                identity=identity or "",
                count=1,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    IdentityWarning.day,
                    IdentityWarning.route,
                    IdentityWarning.reason,
                    IdentityWarning.identity,
                ],
                set_={"count": IdentityWarning.count + 1},
            )
            await session.execute(stmt)
    return reason


async def _via_http() -> bool:
    return True


#: ``True`` when FastAPI called the handler for an HTTP request, ``False``
#: (the parameter's default) when another module calls the handler as a plain
#: function. The web UI calls the API handlers directly and counts its own
#: requests under ``ui:`` route names (``web.routes``, PR3); counting them here
#: as well would put UI traffic under API route names and count it twice.
#: Pinned by
#: ``tests/unit/test_identity_registry.py::test_via_http_is_true_only_through_fastapi``
#: and ``tests/integration/test_ui_identity.py::test_each_ui_entry_counts_once_under_its_ui_route``.
ViaHttp = Annotated[bool, Depends(_via_http)]
