"""``session_operator_end``: close a loop session row without its claim token.

T-conclair-session-operator-end-without-claim-token, design v1 (msg-166) as
amended through v6 (msg-180), go msg-181. D-3 of spirrow-mindwire msg-11737.

Order of decisions (v1 §2, v4 Obj-3-4):

Before the transaction (``authorize_principal``):

0. (route) the body must be schema-valid -- a malformed body is a 422
   whoever sends it.
1. ``principal_peer_uid`` unset -> 403 ``OperatorEndNotAllowed``
   (``peer_uid_unset``): without the per-connection peer check, nothing
   binds the declared principal to a caller.
2. ``operator_end_grants`` empty -> 403 (``grants_empty``).
3. principal not a key of the grants -> 403 (``principal``).
3a. (route, ``principal_app.require_checked_listener``) the app was started
   by ``main`` and this connection's peer uid was verified -> otherwise 403
   (``startup_unchecked`` / ``peer_unverified``).

Inside one transaction, after ``agent_session._locked`` (the one
``agent_sessions`` lock site):

4. no row -> 404 ``operator_end_session_not_found``.
5. ``row.host`` not among the principal's hosts -> 403 (``host``).
6. ``source != 'loop'`` -> 409 ``not_loop``.
7. ``ended_at`` set -> 200 ``already_ended``; nothing is written, and
   ``audit_id`` is the existing audit row's id or ``null``.
7a-7e. server-side quiescence (``check_quiescent``,
   T-conclair-operator-end-stage2-prereqs v2 §2 as amended through v2.3,
   msg-205 / msg-207 / msg-209 / msg-211, ruling B msg-204) -> 409
   ``quiescence_unverifiable`` / ``not_quiescent``.
8. evidence contract (``check_evidence``) -> 422 ``evidence_missing`` /
   ``evidence_mismatch`` / ``evidence_unstorable``.
9. ruling reference -> 422 ``ruling_not_found``.
10. write ``ended_at`` / ``end_reason`` and INSERT the audit row; a failed
    INSERT rolls the close back with it (the caller owns the transaction).

Steps 1-3 read the *effective* grants -- what the principal app's startup
matched against the approval record (``services.operator_end_approval``) --
never ``Settings.operator_end_grants`` directly (v2.3 Obj-4-3).

What step 7 establishes, and what it does not: the last liveness declaration
Conclair *accepted* for this row is more than 3N old on the database clock,
under the row lock that every declaration also takes. It does not establish
that the runner, or any child process it left, has stopped -- a runner cut
off from Conclair may still be working (v2.1 Obj-2-1). The host-side
evidence (step 8) stays required, and this is not the liveness judgement of
a Magickit identity claim (ADR-2026-12-08-27 is named here only to say this
check is not that; its text was not read for this change).

The server checks that the evidence is *consistent* -- the fields PR-B's
dry-run emits are present, typed, say ``would_close``, and name this row --
not that it is *true*; it is recorded as sent.

``claimed_os_user`` is never read by any decision above.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.config import Settings
from spirrow_conclair.exceptions import (
    ChatroomOperatorEndNotFoundError,
    ChatroomOperatorEndPermissionError,
    ChatroomOperatorEndStateError,
    ChatroomOperatorEndUnprocessableError,
)
from spirrow_conclair.models import (
    AgentSession,
    AgentSessionOperatorEnd,
    ChatroomEvent,
    ChatroomIdentity,
    Message,
)
from spirrow_conclair.schemas.operator_end import RULING_RE, OperatorEndRequest
from spirrow_conclair.services import agent_session as _agent_session
from spirrow_conclair.services.agent_session import _locked

#: D-3: the prefix of every end_reason this path writes, the same shape as
#: the 2026-12-09 manual close. The principal is NOT copied here (v2 Obj-5):
#: it stays in the audit table only.
END_REASON_PREFIX = "operator_recovered (without claim token): "

#: The four evidence items of PR-B's dry-run (spirrow-mindwire 8a0505c4,
#: ``session_board_without_record.dry_run``).
EVIDENCE_ITEMS = ("row_open", "no_process", "no_lease", "run_ended")


#: The liveness contract's N in seconds (ruling B, msg-204; v2 §1, msg-205).
#: The Mindwire loop runner declares this value on ``start`` and sends
#: ``kind=declare`` every N seconds. A row declaring any other value -- or
#: none -- is not closed here. The one constant on this side; the other side
#: holds its own copy and a contract test on each side pins 300.
LIVENESS_INTERVAL_S = 300

#: How many intervals of silence make a row stale: 3, so two missed
#: declarations in a row do not close it (v2 §1).
STALE_INTERVALS = 3


def stale_after(interval_s: int) -> timedelta:
    return timedelta(seconds=STALE_INTERVALS * interval_s)


def is_stale(last_declared_at: datetime, db_now: datetime, interval_s: int) -> bool:
    """Strictly more than 3N old: exactly 3N is *not* stale (msg-204 "3 倍より古い").
    Pinned at the boundary by tests/unit/test_operator_end_quiescence.py::test_is_stale_boundary."""
    return db_now - last_declared_at > stale_after(interval_s)


def end_reason_for(ruling: str) -> str:
    return f"{END_REASON_PREFIX}ruling={ruling}"


def authorize_principal(
    settings: Settings, effective_grants: Mapping[str, list[str]], principal: str
) -> list[str]:
    """Steps 1-3: the hosts ``principal`` may close, or raise 403.

    ``effective_grants`` is what startup matched against the approval record
    (``services.operator_end_approval.resolve_effective_grants``); empty when
    the match failed, whatever ``Settings.operator_end_grants`` holds.
    """
    if settings.principal_peer_uid is None:
        raise ChatroomOperatorEndPermissionError(
            "peer_uid_unset",
            "operator_end is disabled while principal_peer_uid is unset",
        )
    grants = effective_grants
    if not grants:
        raise ChatroomOperatorEndPermissionError(
            "grants_empty", "operator_end is disabled (no effective operator_end grants)"
        )
    hosts = grants.get(principal)
    if hosts is None:
        raise ChatroomOperatorEndPermissionError(
            "principal", "this principal is not granted operator_end"
        )
    return hosts


# --- the evidence contract ---------------------------------------------------


def _missing(path: str) -> ChatroomOperatorEndUnprocessableError:
    return ChatroomOperatorEndUnprocessableError(
        "evidence_missing",
        f"evidence field {path} is missing or not of the required type",
        details={"field": path},
    )


def _mismatch(path: str) -> ChatroomOperatorEndUnprocessableError:
    # Names the field, never the value sent or the value stored.
    return ChatroomOperatorEndUnprocessableError(
        "evidence_mismatch",
        f"evidence field {path} does not hold for this row",
        details={"field": path},
    )


def _get(obj: Mapping[str, Any], key: str, path: str, kind: type) -> Any:
    """``obj[key]`` if present and of type ``kind`` (``bool`` and ``int`` are
    told apart: ``1`` is not ``True``), else ``evidence_missing``."""
    if key not in obj:
        raise _missing(path)
    value = obj[key]
    if kind is bool or kind is int:
        if type(value) is not kind:
            raise _missing(path)
    elif not isinstance(value, kind):
        raise _missing(path)
    return value


def check_evidence(evidence: Mapping[str, Any], *, uuid: str, row: AgentSession) -> None:
    """The PR-B dry-run JSON contract (v2 Obj-2, msg-168), or raise 422.

    Every field below is required. Absent or wrongly typed ->
    ``evidence_missing``; present but false or naming another row ->
    ``evidence_mismatch``; anything ``jsonb`` cannot store ->
    ``evidence_unstorable``. Unknown extra keys are kept and recorded. Where
    each field lives is taken from 8a0505c4's producer; the contract test
    feeds that producer's real output
    (``tests/data/operator_end/pr_b_dry_run_would_close.json``).
    """
    if _get(evidence, "uuid", "uuid", str) != uuid:
        raise _mismatch("uuid")
    if _get(evidence, "project", "project", str) != row.project:
        raise _mismatch("project")
    if _get(evidence, "dry_run", "dry_run", bool) is not True:
        raise _mismatch("dry_run")
    if _get(evidence, "would_close", "would_close", bool) is not True:
        raise _mismatch("would_close")
    if _get(evidence, "failed", "failed", list) != []:
        raise _mismatch("failed")
    _get(evidence, "state_dir", "state_dir", str)
    if not _get(evidence, "host_premise", "host_premise", str):
        raise _missing("host_premise")
    items = _get(evidence, "evidence", "evidence", dict)
    for name in EVIDENCE_ITEMS:
        item = _get(items, name, f"evidence.{name}", dict)
        _get(item, "detail", f"evidence.{name}.detail", str)
        if _get(item, "holds", f"evidence.{name}.holds", bool) is not True:
            raise _mismatch(f"evidence.{name}.holds")
    run_ended = items["run_ended"]
    if _get(run_ended, "run_ended", "evidence.run_ended.run_ended", str) != "proven":
        raise _mismatch("evidence.run_ended.run_ended")
    line = _get(items["row_open"], "claim_line", "evidence.row_open.claim_line", dict)
    if _get(line, "uuid", "evidence.row_open.claim_line.uuid", str) != uuid:
        raise _mismatch("evidence.row_open.claim_line.uuid")
    if _get(line, "v2", "evidence.row_open.claim_line.v2", bool) is not True:
        raise _mismatch("evidence.row_open.claim_line.v2")
    if _get(line, "verdict", "evidence.row_open.claim_line.verdict", str) != "clear":
        raise _mismatch("evidence.row_open.claim_line.verdict")
    # The host: PR-B's ``host_premise`` is a fixed sentence and names no
    # host; the claim line's ``host`` is the host the dry-run attributed the
    # row to. It must equal the locked row's host exactly.
    if _get(line, "host", "evidence.row_open.claim_line.host", str) != row.host:
        raise _mismatch("evidence.row_open.claim_line.host")
    # Every other identity the document asserts must agree with the locked
    # row too, so a self-contradictory document is refused (PR #49 gate
    # round 1, item 3). The producer emits all of these on would_close=true.
    for key, want in (
        ("project", row.project),
        ("thread", row.thread_id),
        ("identity", row.identity),
    ):
        if _get(line, key, f"evidence.row_open.claim_line.{key}", str) != want:
            raise _mismatch(f"evidence.row_open.claim_line.{key}")
    seen = _get(items["row_open"], "row", "evidence.row_open.row", dict)
    for key, want in (
        ("thread", row.thread_id),
        ("identity", row.identity),
        ("source", "loop"),
    ):
        if _get(seen, key, f"evidence.row_open.row.{key}", str) != want:
            raise _mismatch(f"evidence.row_open.row.{key}")
    if "ended_at" not in seen:
        raise _missing("evidence.row_open.row.ended_at")
    if seen["ended_at"] is not None:
        raise _mismatch("evidence.row_open.row.ended_at")
    check_storable(evidence)


def _unstorable(path: str) -> ChatroomOperatorEndUnprocessableError:
    return ChatroomOperatorEndUnprocessableError(
        "evidence_unstorable",
        f"evidence at {path} cannot be stored as PostgreSQL jsonb",
        details={"field": path},
    )


def _storable_text(text: str) -> bool:
    if "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # an unpaired surrogate from a JSON escape
        return False
    return True


def check_storable(value: Any, path: str = "evidence") -> None:
    """Refuse what ``jsonb`` cannot hold, before the write, as a coded 422
    (``evidence_unstorable``): U+0000 or an unpaired surrogate in any key or
    string, and a non-finite number (Python's JSON decoder accepts ``NaN`` /
    ``Infinity``). Walks every nesting level. Pinned by
    tests/unit/test_operator_end.py::test_unstorable_evidence_is_refused and
    tests/integration/test_api_operator_end.py::test_nul_in_evidence_is_a_coded_422.
    """
    if isinstance(value, str):
        if not _storable_text(value):
            raise _unstorable(path)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise _unstorable(path)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not _storable_text(key):
                raise _unstorable(path)
            check_storable(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            check_storable(item, f"{path}[{i}]")


async def ruling_exists(session: AsyncSession, ruling: str) -> bool:
    """Step 9: the msg the ruling names exists in this DB. A reference
    check only -- it does not establish that the msg is a ruling, or by
    whom (v2 Obj-6)."""
    match = RULING_RE.fullmatch(ruling)
    if match is None:  # the schema already refused it; kept fail-closed
        return False
    project, msg_id = match.group(1), match.group(2)
    found = await session.scalar(
        select(Message.msg_id).where(Message.project == project, Message.msg_id == msg_id)
    )
    return found is not None


# --- server-side quiescence (steps 7a-7e) ---------------------------------


def _unverifiable(signal: str, message: str) -> ChatroomOperatorEndStateError:
    return ChatroomOperatorEndStateError(
        "quiescence_unverifiable", message, details={"signal": signal}
    )


def _not_quiescent(signal: str, seconds_since: float | None) -> ChatroomOperatorEndStateError:
    details: dict[str, Any] = {"signal": signal}
    if seconds_since is not None:
        details["seconds_since"] = int(seconds_since)
    return ChatroomOperatorEndStateError(
        "not_quiescent", "the row is not quiescent by the server's own records", details=details
    )


_NON_ALNUM = re.compile(r"[^a-z0-9]", re.IGNORECASE | re.ASCII)


def _approx_key(name: str) -> str:
    """The approximate key of the auxiliary activity check (v2.1 Obj-2-4).

    Private on purpose (v2.2 Obj-3-2): it folds ``a-bc`` and ``ab-c`` together,
    so it is used only to *add* refusals, only for actors absent from the
    registry copy, and never to decide that two names are one identity.
    The identity contract stays exact match (``services.identity``).
    """
    return _NON_ALNUM.sub("", name).lower()


def _actor_is_row_identity(actor: str, identity: str, registered: set[str]) -> bool:
    if actor == identity:
        return True
    if actor in registered:  # another registered identity: never folded
        return False
    return _approx_key(actor) == _approx_key(identity)


async def check_declaration_listener(
    session: AsyncSession, *, db_now: datetime, window: timedelta
) -> None:
    """Step 7c's declaration-listener check: a stub that always refuses
    (``not_quiescent``, ``signal=server_listener_unconfirmed``).

    The declaration listener is another process; while it was down no
    declaration could land, so a stale row does not show a stopped runner.
    Until the availability check (design v2.5, a separate PR) replaces this
    stub, no close passes step 7c. Pinned by
    tests/unit/test_operator_end_quiescence.py::test_declaration_listener_stub_always_refuses.
    """
    del session, db_now, window
    raise _not_quiescent("server_listener_unconfirmed", None)


async def check_quiescent(
    session: AsyncSession,
    row: AgentSession,
    *,
    db_now: datetime,
    server_uptime_s: float,
) -> None:
    """Steps 7a-7e, under the row lock; raise 409 or return.

    7a. ``liveness_interval_s`` is not the contract's N (NULL included) ->
        ``quiescence_unverifiable`` (``signal=contract``).
    7b. ``last_declared_at`` is not more than 3N old on ``db_now`` ->
        ``not_quiescent`` (``signal=liveness``). Every declaration takes the
        same row lock, so none lands between this and the close.
    7c. this app has served for at most 3N (``server_uptime_s``, from its
        lifespan startup) -> ``not_quiescent`` (``signal=server_recent_start``);
        then ``check_declaration_listener`` (see there).
    7d. ``identity`` NULL or not in the registry copy (exact match) ->
        ``quiescence_unverifiable`` (``signal=identity``).
    7e. auxiliary, refusal only: an event in the row's project within 3N whose
        actor is the identity, or an unregistered actor with the same
        approximate key -> ``not_quiescent`` (``signal=activity``). Events do
        not take the row lock, so this is never a reason *to* close. Events
        are streamed newest first and the first match stops the read, so the
        window is never loaded whole under the row lock.
    """
    interval = row.liveness_interval_s
    if interval != LIVENESS_INTERVAL_S:
        raise _unverifiable("contract", "the row is not under the liveness contract")
    assert interval is not None
    window = stale_after(interval)
    if not is_stale(row.last_declared_at, db_now, interval):
        raise _not_quiescent("liveness", (db_now - row.last_declared_at).total_seconds())
    if server_uptime_s <= window.total_seconds():
        raise _not_quiescent("server_recent_start", None)
    await check_declaration_listener(session, db_now=db_now, window=window)
    identity = row.identity
    if identity is None:
        raise _unverifiable("identity", "the row has no identity to check activity against")
    registered = set((await session.scalars(select(ChatroomIdentity.name))).all())
    if identity not in registered:
        raise _unverifiable("identity", "the row's identity is not in the registry copy")
    events = await session.stream(
        select(ChatroomEvent.actor, ChatroomEvent.timestamp)
        .where(
            ChatroomEvent.project == row.project,
            ChatroomEvent.timestamp > db_now - window,
        )
        .order_by(ChatroomEvent.timestamp.desc())
    )
    try:
        async for actor, at in events:
            if _actor_is_row_identity(actor, identity, registered):
                raise _not_quiescent("activity", (db_now - at).total_seconds())
    finally:
        await events.close()


async def _existing_audit_id(session: AsyncSession, uuid: str) -> int | None:
    result: int | None = await session.scalar(
        select(AgentSessionOperatorEnd.id).where(AgentSessionOperatorEnd.cc_session_uuid == uuid)
    )
    return result


async def operator_end(
    session: AsyncSession,
    uuid: str,
    req: OperatorEndRequest,
    hosts: list[str],
    *,
    server_uptime_s: float,
) -> tuple[str, AgentSession, int | None]:
    """Steps 4-10 inside the caller's transaction.

    Returns ``(result, row, audit_id)``. ``hosts`` is what
    ``authorize_principal`` returned for ``req.authenticated_principal``;
    ``server_uptime_s`` is how long this process has served (step 7c).
    ``ended_at`` / ``closed_at`` are the database clock read once after the
    lock, the same value the staleness judgement used.
    """
    row = await _locked(session, uuid)
    if row is None:
        raise ChatroomOperatorEndNotFoundError(uuid)
    if row.host is None or row.host not in hosts:
        raise ChatroomOperatorEndPermissionError(
            "host", "this principal is not granted operator_end on the row's host"
        )
    if row.source != "loop":
        raise ChatroomOperatorEndStateError("not_loop", "only a source='loop' row can be closed")
    if row.ended_at is not None:
        return "already_ended", row, await _existing_audit_id(session, uuid)
    now = await _agent_session.db_now(session)
    await check_quiescent(session, row, db_now=now, server_uptime_s=server_uptime_s)
    check_evidence(req.evidence, uuid=uuid, row=row)
    if not await ruling_exists(session, req.ruling):
        raise ChatroomOperatorEndUnprocessableError(
            "ruling_not_found", "the msg the ruling names does not exist"
        )

    row.ended_at = now
    row.end_reason = end_reason_for(req.ruling)
    audit = AgentSessionOperatorEnd(
        cc_session_uuid=uuid,
        authenticated_principal=req.authenticated_principal,
        claimed_os_user=req.claimed_os_user,
        host=row.host,
        closed_at=now,
        ruling=req.ruling,
        evidence_json=dict(req.evidence),
    )
    session.add(audit)
    await session.flush()
    return "ended", row, audit.id


__all__ = [
    "END_REASON_PREFIX",
    "EVIDENCE_ITEMS",
    "LIVENESS_INTERVAL_S",
    "STALE_INTERVALS",
    "authorize_principal",
    "check_evidence",
    "check_quiescent",
    "is_stale",
    "stale_after",
    "check_storable",
    "end_reason_for",
    "operator_end",
    "ruling_exists",
]
