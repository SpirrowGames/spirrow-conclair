"""``POST /v1/agent_sessions/{uuid}/operator_end`` against a real Postgres.

T-conclair-session-operator-end-without-claim-token v1 §2-§4 (msg-166) as
amended by v2 (msg-168) and v4 / v5 (msg-176 / msg-178). The two cases the
thread requires (msg-163): an unauthorised call is refused and leaves the
row open, and a failed audit write rolls the close back. Plus every other
refusal, ``already_ended`` with and without an audit row, the race with
``PUT kind=end`` in both orders on separate DB sessions, two operator_ends
at once, and the append-only trigger of migration 0016.

The peer uid itself is a socket property and is tested on a real socket in
``tests/unit/test_operator_end_startup.py``; here ``principal_peer_uid`` is
just set, so the HTTP layer behind it can be exercised.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spirrow_conclair.models import AgentSession, AgentSessionOperatorEnd, Message
from spirrow_conclair.schemas.agent_session import DeclareAgentSessionRequest
from spirrow_conclair.schemas.operator_end import OperatorEndRequest
from spirrow_conclair.services import agent_session as agent_session_svc
from spirrow_conclair.services import operator_end as operator_end_svc
from spirrow_conclair.services import operator_end_approval as approval_svc

FIXTURE = Path(__file__).parent.parent / "data" / "operator_end" / "pr_b_dry_run_would_close.json"
_FX: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
UUID: str = _FX["row"]["cc_session_uuid"]
HOST: str = _FX["row"]["host"]
SECRET = "mw-session-7f3a"
OPERATOR = "google:operator@example.com"
OTHER = "google:other@example.com"
RELAY = "tailnet:magickit-relay"
RULING_PROJECT = "rulings"
PEER_UID = 4242
RULING = f"{RULING_PROJECT}/msg-001"
LOOP: dict[str, Any] = {
    "project": _FX["row"]["project"],
    "source": "loop",
    "identity": _FX["row"]["identity"],
    "instance_id": "implementer-1",
    "embodiment": "terminal_coding_agent",
    "host": HOST,
    "thread_id": _FX["row"]["thread_id"],
    "mindwire_session_id": SECRET,
    "transcript_path": "/t.jsonl",
    "liveness_interval_s": 300,
}
#: Long enough that step 7c (server_recent_start) never fires by accident.
UPTIME_S = 10_000.0


def _evidence() -> dict[str, Any]:
    return copy.deepcopy(_FX["dry_run_json"])


def _body(**over: Any) -> dict[str, Any]:
    return {
        "authenticated_principal": OPERATOR,
        "claimed_os_user": "sgadmin",
        "ruling": RULING,
        "evidence": _evidence(),
        **over,
    }


def _make_uds(
    *,
    checked: bool = True,
    effective: dict[str, list[str]] | None = None,
    uptime_s: float = UPTIME_S,
    **update: Any,
) -> Callable[[], AsyncClient]:
    """The principal app. ``checked=True`` stands in for the listener ``main``
    builds: it sets the startup flag ``main`` sets after the startup check,
    and puts the peer uid the peer-checked protocol would have verified into
    each request's ``scope["state"]`` (the real protocol does this on a real
    socket: tests/unit/test_operator_end_startup.py::
    test_listener_marks_a_verified_connection)."""
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    settings = get_settings().model_copy(
        update={
            "relay_principal": RELAY,
            "principal_peer_uid": PEER_UID,
            "operator_end_grants": {OPERATOR: [HOST]},
            **update,
        }
    )
    app = create_principal_app(settings)
    # Stands in for a matched approval (services.operator_end_approval): the
    # effective grants are the settings' unless a test says otherwise. The
    # approval match itself is exercised by the tests at the end of the file.
    app.state.operator_end_effective_grants = (
        settings.operator_end_grants if effective is None else effective
    )
    app.state.started_monotonic = time.monotonic() - uptime_s
    return _client_for(app, checked=checked)


def _client_for(app: Any, *, checked: bool = True) -> Callable[[], AsyncClient]:
    if not checked:
        return lambda: AsyncClient(transport=ASGITransport(app=app), base_url="http://principal")
    from spirrow_conclair.principal_app import PEER_VERIFIED_STATE_KEY

    app.state.operator_end_startup_checked = True

    async def listener(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = {
                **scope,
                "state": {**scope.get("state", {}), PEER_VERIFIED_STATE_KEY: PEER_UID},
            }
        await app(scope, receive, send)

    return lambda: AsyncClient(transport=ASGITransport(app=listener), base_url="http://principal")


class _Heartbeat:
    """A real declaration-listener heartbeat (``record_listener_heartbeat``
    as ``TEST_WRITER``) every 50 ms, standing in for ``main.lifespan``, so
    step 7c's confirmation runs its production path (no bypass; PR #50 gate
    round 5 advisory)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._factory = session_factory
        self._task: asyncio.Task[None] | None = None

    async def _beat(self) -> None:
        from spirrow_conclair.services.listener_start import (
            DECLARATION_LISTENER,
            record_listener_heartbeat,
        )

        while True:
            async with self._factory() as s:
                await record_listener_heartbeat(s, DECLARATION_LISTENER, TEST_WRITER)
                await s.commit()
            await asyncio.sleep(0.05)

    def start(self) -> None:
        self._task = asyncio.create_task(self._beat())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None


@pytest.fixture
async def declaration_heartbeat(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Heartbeat]:
    monkeypatch.setattr(operator_end_svc, "CONFIRM_POLL_S", 0.02)
    beat = _Heartbeat(session_factory)
    beat.start()
    yield beat
    await beat.stop()


@pytest.fixture
async def uds(
    client: AsyncClient, declaration_heartbeat: _Heartbeat
) -> AsyncIterator[AsyncClient]:
    """The principal app with operator_end enabled for OPERATOR on HOST,
    with the declaration listener beating (``declaration_heartbeat``)."""
    async with _make_uds()() as c:
        yield c


async def _backdate(
    session_factory: async_sessionmaker[AsyncSession], uuid: str = UUID, seconds: float = 901
) -> None:
    async with session_factory() as s:
        await s.execute(
            text(
                "UPDATE agent_sessions SET last_declared_at = "
                "clock_timestamp() - make_interval(secs => :secs) WHERE cc_session_uuid = :u"
            ),
            {"secs": seconds, "u": uuid},
        )
        await s.commit()


async def _register(session_factory: async_sessionmaker[AsyncSession], *names: str) -> None:
    async with session_factory() as s:
        for name in names:
            await s.execute(
                text("INSERT INTO chatroom_identities (name) VALUES (:n) ON CONFLICT DO NOTHING"),
                {"n": name},
            )
        await s.commit()


@pytest.fixture
async def seeded(client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]) -> None:
    """An open loop row under the liveness contract whose last declaration is
    more than 3N old, its identity in the registry copy, and the msg the
    ruling names (in another project, so its event is not row activity)."""
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "start"})
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/v1/projects/{RULING_PROJECT}/threads",
        json={"thread_id": "T-r", "title": "r", "owner": "Bohr", "propose_content": "ruling"},
    )
    assert r.status_code == 201, r.text
    await _backdate(session_factory)
    await _register(session_factory, LOOP["identity"])
    await _listener_started(session_factory, 3600)


#: The writer ``_listener_started`` records (0018 ``writer_id``).
TEST_WRITER = "test-writer"


async def _listener_started(
    session_factory: async_sessionmaker[AsyncSession],
    seconds_ago: float,
    seen_ago: float = 5.0,
) -> None:
    """Record the declaration listener's availability window as opened
    ``seconds_ago`` with its last heartbeat ``seen_ago`` on the DB clock
    (0018), standing in for ``main.lifespan``."""
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO listener_starts (listener, started_at, last_seen_at, writer_id) "
                "VALUES ('declaration', clock_timestamp() - make_interval(secs => :secs), "
                "clock_timestamp() - make_interval(secs => :seen), :writer) "
                "ON CONFLICT (listener) DO UPDATE SET started_at = EXCLUDED.started_at, "
                "last_seen_at = EXCLUDED.last_seen_at, writer_id = EXCLUDED.writer_id"
            ),
            {"secs": seconds_ago, "seen": seen_ago, "writer": TEST_WRITER},
        )
        await s.commit()


async def _call(uds: AsyncClient, uuid: str = UUID, **over: Any) -> Any:
    return await uds.post(f"/v1/agent_sessions/{uuid}/operator_end", json=_body(**over))


async def _row(db: AsyncSession, uuid: str = UUID) -> AgentSession:
    db.expire_all()
    row = await db.get(AgentSession, uuid)
    assert row is not None
    return row


async def _audits(db: AsyncSession) -> int:
    return (await db.scalar(select(func.count()).select_from(AgentSessionOperatorEnd))) or 0


async def _assert_untouched(db: AsyncSession) -> None:
    row = await _row(db)
    assert row.ended_at is None and row.end_reason is None
    assert await _audits(db) == 0


def _err(resp: Any) -> tuple[int, str, dict[str, Any]]:
    body = resp.json()
    return resp.status_code, body.get("error_type"), body.get("details", {})


# --- success -------------------------------------------------------------------


async def test_close_writes_end_and_audit_in_one_go(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    resp = await _call(uds)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"] == "ended" and body["cc_session_uuid"] == UUID
    assert isinstance(body["audit_id"], int)
    assert body["board_state"] == {"state": "terminated", "reason": None}

    row = await _row(db_session)
    assert row.end_reason == f"operator_recovered (without claim token): ruling={RULING}"
    assert OPERATOR not in row.end_reason
    audit = (await db_session.execute(select(AgentSessionOperatorEnd))).scalar_one()
    assert audit.id == body["audit_id"]
    assert audit.cc_session_uuid == UUID
    assert audit.authenticated_principal == OPERATOR
    assert audit.claimed_os_user == "sgadmin"
    assert audit.host == HOST
    assert audit.ruling == RULING
    assert audit.evidence_json == _evidence()
    assert audit.closed_at == row.ended_at


# --- unauthorised calls are refused, and the row stays open -------------------------


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        ({"operator_end_grants": {}}, "grants_empty"),
        ({"principal_peer_uid": None}, "peer_uid_unset"),
        ({"operator_end_grants": {OTHER: [HOST]}}, "principal"),
        ({"operator_end_grants": {OPERATOR: ["host-b"]}}, "host"),
    ],
)
async def test_unauthorised_call_is_refused_and_writes_nothing(
    seeded: None, db_session: AsyncSession, update: dict[str, Any], reason: str
) -> None:
    async with _make_uds(**update)() as uds:
        status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details.get("reason")) == (403, "OperatorEndNotAllowed", reason)
    await _assert_untouched(db_session)


async def test_claimed_os_user_does_not_authorise(seeded: None, db_session: AsyncSession) -> None:
    """Naming the granted operator as the OS user changes nothing (v2 Obj-4)."""
    async with _make_uds(operator_end_grants={"google:sgadmin@example.com": [HOST]})() as uds:
        for user in ("sgadmin", "operator", "root"):
            status, _, details = _err(
                await _call(uds, authenticated_principal=OTHER, claimed_os_user=user)
            )
            assert (status, details.get("reason")) == (403, "principal")
    await _assert_untouched(db_session)


async def test_relay_principal_is_refused(seeded: None, db_session: AsyncSession) -> None:
    async with _make_uds(operator_end_grants={RELAY: [HOST]})() as uds:
        status, error_type, _ = _err(await _call(uds, authenticated_principal=RELAY))
    assert (status, error_type) == (403, "RelayPrincipalScope")
    await _assert_untouched(db_session)


async def test_missing_or_malformed_principal_is_refused(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    for principal in (None, "operator", "google:a b"):
        body = _body(authenticated_principal=principal)
        if principal is None:
            del body["authenticated_principal"]
        resp = await uds.post(f"/v1/agent_sessions/{UUID}/operator_end", json=body)
        assert _err(resp)[:2] == (422, "PrincipalInvalid")
    await _assert_untouched(db_session)


async def test_tcp_app_has_no_operator_end(
    client: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    resp = await client.post(f"/v1/agent_sessions/{UUID}/operator_end", json=_body())
    assert resp.status_code in (404, 405)
    await _assert_untouched(db_session)


async def test_authorisation_comes_before_the_row_lookup(client: AsyncClient) -> None:
    """An ungranted principal gets 403 for a uuid with no row, never 404."""
    async with _make_uds(operator_end_grants={OTHER: [HOST]})() as uds:
        status, error_type, _ = _err(await _call(uds, uuid="no-such-uuid"))
    assert (status, error_type) == (403, "OperatorEndNotAllowed")


async def test_host_authorisation_follows_the_row_read_and_precedes_evidence(
    seeded: None, db_session: AsyncSession
) -> None:
    """A granted principal whose hosts exclude the row's host: the row is read
    first (no row -> 404, not 403), and the host 403 comes before any evidence
    check (broken evidence -> 403 ``host``, not 422). PR #49 gate round 2
    advisory 2."""
    async with _make_uds(operator_end_grants={OPERATOR: ["host-b"]})() as uds:
        status, _, details = _err(await _call(uds, uuid="no-such-uuid"))
        assert (status, details.get("code")) == (404, "operator_end_session_not_found")
        ev = _evidence()
        del ev["evidence"]["no_lease"]
        status, error_type, details = _err(await _call(uds, evidence=ev))
        assert (status, error_type, details.get("reason")) == (
            403,
            "OperatorEndNotAllowed",
            "host",
        )
    await _assert_untouched(db_session)


async def test_exported_factory_without_checked_listener_is_refused(
    seeded: None, db_session: AsyncSession
) -> None:
    """PR #49 gate round 1 item 1: ``create_principal_app`` served by anything
    but ``main``'s checked listener does not run operator_end, even with
    grants and a peer uid configured."""
    async with _make_uds(checked=False)() as uds:
        status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details.get("reason")) == (
        403,
        "OperatorEndNotAllowed",
        "startup_unchecked",
    )
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import PEER_VERIFIED_STATE_KEY, create_principal_app

    app = create_principal_app(
        get_settings().model_copy(
            update={"principal_peer_uid": PEER_UID, "operator_end_grants": {OPERATOR: [HOST]}}
        )
    )
    app.state.operator_end_startup_checked = True
    # As if the approval had matched, so the peer check is what refuses.
    app.state.operator_end_effective_grants = {OPERATOR: [HOST]}
    for state in ({}, {PEER_VERIFIED_STATE_KEY: PEER_UID + 1}, {PEER_VERIFIED_STATE_KEY: None}):

        async def asgi(scope: Any, receive: Any, send: Any, state: Any = state) -> None:
            await app({**scope, "state": dict(state)}, receive, send)

        async with AsyncClient(transport=ASGITransport(app=asgi), base_url="http://p") as uds:
            status, error_type, details = _err(await _call(uds))
        assert (status, details.get("reason")) == (403, "peer_unverified"), state
    await _assert_untouched(db_session)


# --- row states ----------------------------------------------------------------


async def test_no_row_is_404_with_the_application_code(uds: AsyncClient, seeded: None) -> None:
    status, error_type, details = _err(await _call(uds, uuid="no-such-uuid"))
    assert (status, error_type) == (404, "operator_end_session_not_found")
    assert details == {
        "code": "operator_end_session_not_found",
        "cc_session_uuid": "no-such-uuid",
    }


async def test_hook_row_is_not_loop(
    client: AsyncClient, uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    # A hook row carries neither the loop proof nor the liveness contract.
    drop = ("mindwire_session_id", "liveness_interval_s")
    hook = {k: v for k, v in LOOP.items() if k not in drop} | {"source": "hook"}
    r = await client.put("/v1/agent_sessions/h-1", json={**hook, "kind": "start"})
    assert r.status_code == 200
    status, error_type, _ = _err(await _call(uds, uuid="h-1"))
    assert (status, error_type) == (409, "not_loop")
    assert (await _row(db_session, "h-1")).ended_at is None


async def test_second_call_is_already_ended_and_writes_nothing(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    first = (await _call(uds)).json()
    ended_at = (await _row(db_session)).ended_at
    again = await _call(uds, ruling=f"{RULING_PROJECT}/msg-999", evidence={})
    assert again.status_code == 200
    assert again.json()["result"] == "already_ended"
    assert again.json()["audit_id"] == first["audit_id"]
    row = await _row(db_session)
    assert row.ended_at == ended_at and row.end_reason.endswith(f"ruling={RULING}")
    assert await _audits(db_session) == 1


async def test_row_ended_otherwise_is_already_ended_with_null_audit(
    client: AsyncClient, uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    r = await client.put(
        f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "end", "end_reason": "normal"}
    )
    assert r.status_code == 200
    resp = await _call(uds)
    assert resp.json()["result"] == "already_ended" and resp.json()["audit_id"] is None
    assert (await _row(db_session)).end_reason == "normal"
    assert await _audits(db_session) == 0


# --- evidence and ruling ---------------------------------------------------------


async def test_evidence_missing_a_field_is_refused(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    ev = _evidence()
    del ev["evidence"]["no_lease"]
    status, error_type, details = _err(await _call(uds, evidence=ev))
    assert (status, error_type, details["field"]) == (422, "evidence_missing", "evidence.no_lease")
    await _assert_untouched(db_session)


async def test_would_close_false_is_refused(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    ev = _evidence()
    ev["would_close"] = False
    assert _err(await _call(uds, evidence=ev))[:2] == (422, "evidence_mismatch")
    await _assert_untouched(db_session)


async def test_ruling_that_names_no_msg_is_refused(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    for ruling in (f"{RULING_PROJECT}/msg-002", "no-project/msg-001", f"{RULING_PROJECT}/msg-1"):
        status, error_type, _ = _err(await _call(uds, ruling=ruling))
        assert (status, error_type) == (422, "ruling_not_found"), ruling
    await _assert_untouched(db_session)


@pytest.mark.parametrize(
    "where",
    ["value", "key"],
)
async def test_nul_in_evidence_is_a_coded_422(
    uds: AsyncClient, seeded: None, db_session: AsyncSession, where: str
) -> None:
    """PR #49 gate round 1 item 4: jsonb cannot hold U+0000; refused before
    the write as ``evidence_unstorable``, not a DB failure."""
    ev = _evidence()
    if where == "value":
        ev["evidence"]["run_ended"]["observed"]["extra"] = "a\u0000b"
    else:
        ev["evidence"]["no_lease"]["k\u0000"] = 1
    status, error_type, _ = _err(await _call(uds, evidence=ev))
    assert (status, error_type) == (422, "evidence_unstorable")
    await _assert_untouched(db_session)


# --- a failed audit write rolls the close back ---------------------------------------


async def test_audit_constraint_violation_rolls_the_close_back(
    uds: AsyncClient, seeded: None, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row fails its DB CHECK (evidence not an object): nothing stays."""
    real = operator_end_svc.AgentSessionOperatorEnd

    def bad_audit(**kw: Any) -> AgentSessionOperatorEnd:
        return real(**{**kw, "evidence_json": [1]})

    monkeypatch.setattr(operator_end_svc, "AgentSessionOperatorEnd", bad_audit)
    resp = await _call(uds)
    assert resp.status_code == 409, resp.text
    await _assert_untouched(db_session)


async def test_audit_insert_exception_rolls_the_close_back(
    uds: AsyncClient, seeded: None, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row is built after ``ended_at`` is set on the row; an
    exception there still leaves the row open."""

    def boom(**kw: Any) -> AgentSessionOperatorEnd:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(operator_end_svc, "AgentSessionOperatorEnd", boom)
    with pytest.raises(RuntimeError, match="audit write failed"):
        await _call(uds)
    await _assert_untouched(db_session)


# --- races (separate DB sessions) ------------------------------------------------------


def _req() -> OperatorEndRequest:
    return OperatorEndRequest.model_validate(_body())


async def _holder_pid(first: AsyncSession) -> int:
    """The backend pid of the first writer's open transaction."""
    pid = await first.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def _blocked(
    task: asyncio.Task[Any],
    session_factory: async_sessionmaker[AsyncSession],
    holder_pid: int,
) -> None:
    """Wait until Postgres shows a backend waiting on a lock in its
    ``SELECT ... FOR UPDATE`` of ``agent_sessions`` *and blocked by the first
    writer's backend* (``holder_pid`` in ``pg_blocking_pids``) -- observed, not
    inferred from elapsed time (PR #49 gate round 1 item 6), and specific to
    this test's contention, so an unrelated lock waiter cannot satisfy it
    (gate round 2 advisory 1). A fresh session per poll: ``pg_stat_activity``
    is snapshotted per transaction."""
    sql = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND query ILIKE '%FROM agent_sessions%' AND query ILIKE '%FOR UPDATE%' "
        "AND CAST(:holder AS integer) = ANY(pg_blocking_pids(pid))"
    )
    for _ in range(200):
        assert not task.done(), "the second writer finished without waiting on the lock"
        async with session_factory() as probe:
            if (await probe.scalar(sql, {"holder": holder_pid}) or 0) >= 1:
                return
        await asyncio.sleep(0.05)
    raise AssertionError("the second writer never waited on the agent_sessions row lock")


async def test_put_end_commits_first_then_operator_end_is_already_ended(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as first:
        async with first.begin():
            holder = await _holder_pid(first)
            await agent_session_svc.declare(
                first,
                UUID,
                DeclareAgentSessionRequest(**{**LOOP, "kind": "end", "end_reason": "normal"}),
            )
            task = asyncio.create_task(_call(uds))
            await _blocked(task, session_factory, holder)
    resp = await task
    assert resp.json()["result"] == "already_ended" and resp.json()["audit_id"] is None
    assert (await _row(db_session)).end_reason == "normal"
    assert await _audits(db_session) == 0


async def test_operator_end_commits_first_then_put_end_is_already_set(
    client: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    declaration_heartbeat: _Heartbeat,
) -> None:
    async with session_factory() as first:
        async with first.begin():
            holder = await _holder_pid(first)
            result, _, _ = await operator_end_svc.operator_end(
                first, UUID, _req(), [HOST], server_uptime_s=UPTIME_S
            )
            assert result == "ended"
            task = asyncio.create_task(
                client.put(
                    f"/v1/agent_sessions/{UUID}",
                    json={**LOOP, "kind": "end", "end_reason": "normal"},
                )
            )
            await _blocked(task, session_factory, holder)
    resp = await task
    assert resp.status_code == 409
    assert resp.json()["details"] == {"field": "ended_at", "reason": "already_set"}
    assert (await _row(db_session)).end_reason.endswith(f"ruling={RULING}")
    assert await _audits(db_session) == 1


async def test_two_operator_ends_close_once_and_audit_once(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    a, b = await asyncio.gather(_call(uds), _call(uds))
    results = sorted(r.json()["result"] for r in (a, b))
    assert results == ["already_ended", "ended"]
    assert a.json()["audit_id"] == b.json()["audit_id"]
    assert await _audits(db_session) == 1


# --- migration 0016: append-only ------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE agent_session_operator_ends SET ruling = 'x/msg-1'",
        "DELETE FROM agent_session_operator_ends",
    ],
)
async def test_audit_rows_refuse_update_and_delete(
    uds: AsyncClient, seeded: None, db_session: AsyncSession, sql: str
) -> None:
    assert (await _call(uds)).status_code == 200
    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(text(sql))
    await db_session.rollback()
    assert await _audits(db_session) == 1


# --- T-conclair-operator-end-stage2-prereqs: server-side quiescence ---------------------
#
# Design v2 (msg-205) as amended through v2.3 (msg-211), go msg-212; ruling B
# (msg-204). Every refusal below writes nothing: the row stays open and no
# audit row appears.


async def test_recent_declaration_refuses_even_consistent_evidence(
    client: AsyncClient, uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare"})
    assert r.status_code == 200, r.text
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (409, "not_quiescent", "liveness")
    await _assert_untouched(db_session)


async def test_declaration_time_is_the_db_clock(
    client: AsyncClient, uds: AsyncClient, db_session: AsyncSession
) -> None:
    """``start`` and ``declare`` take ``clock_timestamp()`` after the lock; an
    application clock is not consulted (v2.1 Obj-2-2), so a row is fresh
    right after ``start`` whatever the writer's clock says."""
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "start"})
    assert r.status_code == 200, r.text
    lag = await db_session.scalar(
        text(
            "SELECT extract(epoch FROM clock_timestamp() - last_declared_at) "
            "FROM agent_sessions WHERE cc_session_uuid = :u"
        ),
        {"u": UUID},
    )
    assert 0 <= float(lag) < 60
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (409, "not_quiescent", "liveness")


@pytest.mark.parametrize(
    ("offset", "closes"),
    [(timedelta(seconds=900), False), (timedelta(seconds=900, microseconds=1), True)],
    ids=["exactly-3N", "3N-plus-1us"],
)
async def test_3n_boundary_on_one_pinned_db_clock(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    offset: timedelta,
    closes: bool,
) -> None:
    """The judgement reads the DB clock in one place (``agent_session.db_now``)
    and judges liveness at u1 (design v2.5 Obj-6-1); both pinned here,
    ``last_declared_at = u1 - 900 s`` is refused and one microsecond older
    closes (v2.2 Obj-3-6)."""
    pinned = await db_session.scalar(text("SELECT clock_timestamp()"))
    await db_session.execute(
        text("UPDATE agent_sessions SET last_declared_at = :t WHERE cc_session_uuid = :u"),
        {"t": pinned - offset, "u": UUID},
    )
    await db_session.commit()

    async def fixed(_session: AsyncSession) -> Any:
        return pinned

    real_confirm = operator_end_svc.confirm_declaration_listener

    async def confirm_at_pinned(session: AsyncSession, **kw: Any) -> Any:
        conf = await real_confirm(session, **kw)
        return operator_end_svc.ListenerConfirmation(
            dataclasses.replace(conf.u1, last_seen_at=pinned), conf.u2
        )

    monkeypatch.setattr(agent_session_svc, "db_now", fixed)
    monkeypatch.setattr(operator_end_svc, "confirm_declaration_listener", confirm_at_pinned)
    resp = await _call(uds)
    if closes:
        assert resp.status_code == 200 and resp.json()["result"] == "ended", resp.text
        assert (await _row(db_session)).ended_at == pinned
    else:
        status, error_type, details = _err(resp)
        assert (status, error_type, details["signal"]) == (409, "not_quiescent", "liveness")
        await _assert_untouched(db_session)


@pytest.mark.parametrize("interval", [None, 60])
async def test_row_outside_the_contract_is_unverifiable(
    client: AsyncClient,
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    interval: int | None,
) -> None:
    other = "u-contract"
    body = {**LOOP, "kind": "start", "liveness_interval_s": interval}
    r = await client.put(f"/v1/agent_sessions/{other}", json=body)
    assert r.status_code == 200, r.text
    await _backdate(session_factory, other, 3600)
    status, error_type, details = _err(await _call(uds, uuid=other))
    assert (status, error_type, details["signal"]) == (409, "quiescence_unverifiable", "contract")
    assert (await _row(db_session, other)).ended_at is None
    assert await _audits(db_session) == 0


async def test_recent_server_start_is_not_quiescent(
    seeded: None, db_session: AsyncSession, declaration_heartbeat: _Heartbeat
) -> None:
    async with _make_uds(uptime_s=0.0)() as uds:
        status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (409, "not_quiescent", "server_recent_start")
    await _assert_untouched(db_session)


async def test_unregistered_identity_is_unverifiable(
    uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    await db_session.execute(text("DELETE FROM chatroom_identities"))
    await db_session.commit()
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (409, "quiescence_unverifiable", "identity")
    await _assert_untouched(db_session)


async def _event(db: AsyncSession, actor: str, thread: str = "T-elsewhere") -> None:
    await db.execute(
        text(
            "INSERT INTO chatroom_events (project, timestamp, actor, action, thread_id) "
            "VALUES (:p, clock_timestamp(), :a, 'mark_read', :t)"
        ),
        {"p": LOOP["project"], "a": actor, "t": thread},
    )
    await db.commit()


@pytest.mark.parametrize("actor", [LOOP["identity"], "heisen-berg", "HEISENBERG"])
async def test_activity_anywhere_in_the_project_refuses(
    uds: AsyncClient, seeded: None, db_session: AsyncSession, actor: str
) -> None:
    """Another thread of the same project counts (v2 §2 step 5); an
    unregistered spelling variant counts too (v2.1 Obj-2-4)."""
    await _event(db_session, actor)
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (409, "not_quiescent", "activity")
    assert actor not in json.dumps(details)
    await _assert_untouched(db_session)


async def test_registered_other_identity_is_not_folded_into_the_row(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _register(session_factory, "Heisen-berg")
    await _event(db_session, "Heisen-berg")
    resp = await _call(uds)
    assert resp.status_code == 200 and resp.json()["result"] == "ended", resp.text


async def test_declare_holding_the_lock_makes_operator_end_refuse(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A declaration that holds the row lock first is seen by operator_end,
    which waits on that lock (msg-204: the judgement is under the lock)."""
    async with session_factory() as first:
        async with first.begin():
            holder = await _holder_pid(first)
            await agent_session_svc.declare(
                first, UUID, DeclareAgentSessionRequest(**{**LOOP, "kind": "declare"})
            )
            task = asyncio.create_task(_call(uds))
            await _blocked(task, session_factory, holder)
    status, error_type, details = _err(await task)
    assert (status, error_type, details["signal"]) == (409, "not_quiescent", "liveness")
    await _assert_untouched(db_session)


async def test_declare_after_the_close_is_already_ended(
    client: AsyncClient, uds: AsyncClient, seeded: None, db_session: AsyncSession
) -> None:
    resp = await _call(uds)
    assert resp.json()["result"] == "ended", resp.text
    ended = await _row(db_session)
    before = ended.last_declared_at
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare"})
    assert r.status_code == 409
    assert r.json()["details"] == {"field": "ended_at", "reason": "already_ended"}
    assert (await _row(db_session)).last_declared_at == before


async def test_response_carries_liveness_interval(client: AsyncClient, seeded: None) -> None:
    r = await client.get("/v1/agent_sessions", params={"project": LOOP["project"]})
    assert r.status_code == 200
    (item,) = r.json()["items"]
    assert item["liveness_interval_s"] == 300
    assert "mindwire_session_id" not in item


async def test_liveness_interval_is_immutable(client: AsyncClient, seeded: None) -> None:
    r = await client.put(
        f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare", "liveness_interval_s": 60}
    )
    assert r.status_code == 409
    assert r.json()["details"] == {"field": "liveness_interval_s", "reason": "immutable"}


# --- the startup approval match (v2.2 Obj-3-4 / 3-5, v2.3 Obj-4-2 / 4-3) -------------


async def _authenticated_msg(
    uds_client: AsyncClient, db: AsyncSession, principal: str, thread: str, content: str
) -> str:
    r = await uds_client.post(
        f"/v1/projects/{RULING_PROJECT}/threads",
        json={
            "thread_id": thread,
            "title": thread,
            "owner": "Fermi",
            "propose_content": content,
            "authenticated_principal": principal,
        },
    )
    assert r.status_code == 201, r.text
    db.expire_all()
    msg_id = await db.scalar(
        select(Message.msg_id).where(Message.project == RULING_PROJECT, Message.thread_id == thread)
    )
    assert msg_id is not None
    return f"{RULING_PROJECT}/{msg_id}"


async def _run_match(
    grants: dict[str, list[str]], approval: str, caplog: pytest.LogCaptureFixture
) -> tuple[Any, str]:
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import apply_operator_end_approval, create_principal_app

    settings = get_settings().model_copy(
        update={
            "relay_principal": RELAY,
            "principal_peer_uid": PEER_UID,
            "operator_end_grants": grants,
            "operator_end_approval_msg": approval,
        }
    )
    app = create_principal_app(settings)
    with caplog.at_level(logging.INFO, logger="spirrow_conclair.principal_app"):
        await apply_operator_end_approval(app)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("operator_end ")]
    return app, lines[-1]


async def _approval_setup(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    anchor_principal: str | None,
    approver: str,
) -> str:
    """Post an anchor (optional) and an approval naming HOST through the
    principal app, so both carry a recorded ``authenticated_principal``;
    point the code anchor at the first. Returns the approval reference."""
    async with _make_uds()() as writer:
        if anchor_principal is not None:
            anchor = await _authenticated_msg(writer, db, anchor_principal, "T-anchor", "ruling")
            project, msg_id = anchor.split("/")
            monkeypatch.setattr(approval_svc, "OPERATOR_END_OWNER_ANCHOR", (project, msg_id))
        return await _authenticated_msg(
            writer, db, approver, "T-approve", f"approve\nAPPROVED-HOSTS: {HOST}\n"
        )


async def test_mismatched_approval_refuses_the_call(
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-empty settings grants, approval record unmatched (the anchor is
    unset in this release): the startup match leaves no effective grants, a
    call by the very principal and host the settings name is refused, and
    neither ``agent_sessions`` nor the audit table changes (v2.3 Obj-4-3)."""
    approval = await _approval_setup(
        db_session, monkeypatch, anchor_principal=None, approver=OPERATOR
    )
    app, line = await _run_match({OPERATOR: [HOST]}, approval, caplog)
    assert line == "operator_end disabled (approval mismatch: anchor)"
    assert OPERATOR not in line and HOST not in line
    assert app.state.operator_end_effective_grants == {}
    app.state.started_monotonic = time.monotonic() - UPTIME_S
    async with _client_for(app)() as uds:
        status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["reason"]) == (403, "OperatorEndNotAllowed", "grants_empty")
    await _assert_untouched(db_session)


async def test_matched_approval_enables_the_call(
    seeded: None,
    declaration_heartbeat: _Heartbeat,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The control: anchor and approval by the same principal, grants equal to
    the approval -- the same call closes the row."""
    approval = await _approval_setup(
        db_session, monkeypatch, anchor_principal=OPERATOR, approver=OPERATOR
    )
    app, line = await _run_match({OPERATOR: [HOST]}, approval, caplog)
    assert line == f"operator_end enabled (approval {approval.split('/')[1]} matched)"
    app.state.started_monotonic = time.monotonic() - UPTIME_S
    async with _client_for(app)() as uds:
        resp = await _call(uds)
    assert resp.status_code == 200 and resp.json()["result"] == "ended", resp.text


async def test_self_approval_by_another_principal_is_refused(
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """X posts its own approval and the grants are set to match X exactly:
    the anchor names the owner, so the match fails (v2.3 Obj-4-2)."""
    approval = await _approval_setup(
        db_session, monkeypatch, anchor_principal=OPERATOR, approver=OTHER
    )
    app, line = await _run_match({OTHER: [HOST]}, approval, caplog)
    assert line == "operator_end disabled (approval mismatch: anchor)"
    app.state.started_monotonic = time.monotonic() - UPTIME_S
    async with _client_for(app)() as uds:
        resp = await _call(uds, authenticated_principal=OTHER)
    assert _err(resp)[0] == 403
    await _assert_untouched(db_session)


async def test_unapproved_host_is_a_mismatch(
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Approved: HOST. Grants: HOST plus a host added afterwards."""
    approval = await _approval_setup(
        db_session, monkeypatch, anchor_principal=OPERATOR, approver=OPERATOR
    )
    _, line = await _run_match({OPERATOR: [HOST, "host-c"]}, approval, caplog)
    assert line == "operator_end disabled (approval mismatch: hosts)"


# --- PR #50 gate round 1 ------------------------------------------------------


async def test_lost_declaration_listener_is_not_quiescent(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    declaration_heartbeat: _Heartbeat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2, finding 1: a window opened an hour ago whose heartbeats
    stopped 120 s ago (the listener crashed; the principal app and the DB are
    up) refuses the close: no update arrives after the request."""
    await declaration_heartbeat.stop()
    monkeypatch.setattr(operator_end_svc, "AVAILABILITY_GAP_S", 1)
    await _listener_started(session_factory, 3600, seen_ago=120)
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (
        409,
        "not_quiescent",
        "server_listener_unconfirmed",
    )
    await _assert_untouched(db_session)


async def test_new_window_after_the_request_refuses_the_close(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    declaration_heartbeat: _Heartbeat,
) -> None:
    """Design v2.5: a heartbeat from another writer (a restart, or the start
    a pending failure writes) opens a new window; u2 sees it and the close is
    refused as a recent start."""
    from spirrow_conclair.services.listener_start import (
        DECLARATION_LISTENER,
        record_listener_start,
    )

    await declaration_heartbeat.stop()
    async with session_factory() as s:
        await record_listener_start(s, DECLARATION_LISTENER, TEST_WRITER)
        await s.commit()
    declaration_heartbeat.start()
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type) == (409, "not_quiescent")
    assert details["signal"] == "server_recent_start"
    await _assert_untouched(db_session)


async def test_row_lock_timeout_refuses_and_writes_nothing(
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design v2.6 Obj-7-1: ``lock_timeout`` is set before the row lock; a
    lock held by another connection past it refuses the close with
    ``server_listener_unconfirmed`` and the rollback leaves nothing written."""
    monkeypatch.setattr(operator_end_svc, "LOCK_TIMEOUT", "200ms")
    async with session_factory() as holder:
        async with holder.begin():
            await holder.execute(
                text("SELECT 1 FROM agent_sessions WHERE cc_session_uuid = :u FOR UPDATE"),
                {"u": UUID},
            )
            status, error_type, details = _err(await _call(uds))
    assert (status, error_type, details["signal"]) == (
        409,
        "not_quiescent",
        "server_listener_unconfirmed",
    )
    await _assert_untouched(db_session)


async def _listener_row(db: AsyncSession) -> tuple[Any, Any]:
    found = (
        await db.execute(
            text(
                "SELECT started_at, last_seen_at FROM listener_starts "
                "WHERE listener = 'declaration'"
            )
        )
    ).first()
    await db.commit()
    assert found is not None
    return found[0], found[1]


@pytest.mark.parametrize(("seen_ago", "restarts"), [(5.0, False), (25.0, True)])
async def test_heartbeat_restarts_the_window_only_after_a_gap(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    seen_ago: float,
    restarts: bool,
) -> None:
    """Round 2, finding 1: a heartbeat keeps the window across a short pause
    and opens a new one after a gap longer than ``AVAILABILITY_GAP_S``
    (25 s: a delayed write, round 4)."""
    from spirrow_conclair.services.listener_start import (
        DECLARATION_LISTENER,
        record_listener_heartbeat,
    )

    await _listener_started(session_factory, 3600, seen_ago=seen_ago)
    old_start, _ = await _listener_row(db_session)
    async with session_factory() as s:
        before = await s.scalar(text("SELECT clock_timestamp()"))
        await record_listener_heartbeat(s, DECLARATION_LISTENER, TEST_WRITER)
        await s.commit()
    start, seen = await _listener_row(db_session)
    assert seen >= before
    if restarts:
        assert start >= before
    else:
        assert start == old_start


async def test_heartbeat_from_another_writer_opens_a_new_window(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Design v2.5 1-b: a heartbeat whose ``writer_id`` does not own the row
    writes a start (new window, new owner) instead of extending the window."""
    from spirrow_conclair.services.listener_start import (
        DECLARATION_LISTENER,
        record_listener_heartbeat,
    )

    await _listener_started(session_factory, 3600)
    async with session_factory() as s:
        before = await s.scalar(text("SELECT clock_timestamp()"))
        await record_listener_heartbeat(s, DECLARATION_LISTENER, "other-writer")
        await s.commit()
    start, seen = await _listener_row(db_session)
    assert start >= before
    assert seen >= before
    owner = await db_session.scalar(
        text("SELECT writer_id FROM listener_starts WHERE listener = 'declaration'")
    )
    assert owner == "other-writer"


async def test_contended_listener_start_reads_the_clock_after_the_wait(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Round 2, finding 2: a startup write that waits on the row's lock
    records a time after the holder's release, not before the wait."""
    from spirrow_conclair.services.listener_start import (
        DECLARATION_LISTENER,
        record_listener_start,
    )

    await _listener_started(session_factory, 3600)

    async def restart() -> None:
        async with session_factory() as s:
            await record_listener_start(s, DECLARATION_LISTENER, TEST_WRITER)
            await s.commit()

    async with session_factory() as holder:
        async with holder.begin():
            await holder.execute(
                text("SELECT 1 FROM listener_starts WHERE listener = 'declaration' FOR UPDATE")
            )
            pid = await _holder_pid(holder)
            task = asyncio.create_task(restart())
            sql = text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND query ILIKE '%INSERT INTO listener_starts%' "
                "AND CAST(:holder AS integer) = ANY(pg_blocking_pids(pid))"
            )
            for _ in range(200):
                assert not task.done(), "the restart finished without waiting on the lock"
                async with session_factory() as probe:
                    if (await probe.scalar(sql, {"holder": pid}) or 0) >= 1:
                        break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the restart never waited on the listener_starts lock")
            await asyncio.sleep(1.0)
            released = await holder.scalar(text("SELECT clock_timestamp()"))
    await task
    start, seen = await _listener_row(db_session)
    assert start >= released and seen >= released


async def test_declaration_listener_start_is_recorded_on_every_startup(
    database_url: str, db_session: AsyncSession
) -> None:
    """Finding 2: ``main.lifespan`` upserts the start on the DB clock each
    time it starts, before it serves."""
    import os

    os.environ["DATABASE_URL"] = database_url
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.main import create_app, lifespan

    app = create_app(get_settings())
    sql = text("SELECT started_at FROM listener_starts WHERE listener = 'declaration'")
    async with lifespan(app):
        first = await db_session.scalar(sql)
    await db_session.commit()
    assert first is not None
    async with lifespan(app):
        second = await db_session.scalar(sql)
    await db_session.commit()
    assert second is not None and second > first


async def _blocked_on_insert(
    task: asyncio.Task[Any],
    session_factory: async_sessionmaker[AsyncSession],
    holder_pid: int,
) -> None:
    """Like ``_blocked``, for a writer waiting in its INSERT into
    agent_sessions on the first writer's uncommitted row."""
    sql = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND query ILIKE '%INSERT INTO agent_sessions%' "
        "AND CAST(:holder AS integer) = ANY(pg_blocking_pids(pid))"
    )
    for _ in range(200):
        assert not task.done(), "the second writer finished without waiting on the insert"
        async with session_factory() as probe:
            if (await probe.scalar(sql, {"holder": holder_pid}) or 0) >= 1:
                return
        await asyncio.sleep(0.05)
    raise AssertionError("the second writer never waited on the agent_sessions insert")


async def test_losing_first_declaration_reads_the_clock_after_the_wait(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Finding 1: two first declarations for one UUID. The loser waits in its
    INSERT on the winner's open transaction; its ``last_declared_at`` is read
    after that wait, so it is not older than the winner's release."""
    uuid = "u-first-race"
    async with session_factory() as first:
        async with first.begin():
            holder = await _holder_pid(first)
            await agent_session_svc.declare(
                first, uuid, DeclareAgentSessionRequest(**{**LOOP, "kind": "start"})
            )
            task = asyncio.create_task(
                client.put(f"/v1/agent_sessions/{uuid}", json={**LOOP, "kind": "declare"})
            )
            await _blocked_on_insert(task, session_factory, holder)
            await asyncio.sleep(1.0)
            released = await first.scalar(text("SELECT clock_timestamp()"))
    resp = await task
    assert resp.status_code == 200, resp.text
    assert (await _row(db_session, uuid)).last_declared_at >= released


async def test_declaration_failing_after_the_confirmation_then_retry_is_already_ended(
    client: AsyncClient,
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design v2.5 Obj-5-2, failure race: a declaration that returns 500
    after step 7c's confirmation does not stop the close (it is after the
    decision point); the close commits, and the runner's retry gets
    ``already_ended``."""
    from spirrow_conclair.api import agent_sessions as agent_sessions_api
    from spirrow_conclair.exceptions import ChatroomDBError

    real_confirm = operator_end_svc.confirm_declaration_listener
    real_declare = agent_sessions_api.declare

    async def failing_declare(*_a: Any, **_k: Any) -> Any:
        raise ChatroomDBError("db down")

    async def confirm_then_fail(session: AsyncSession, **kw: Any) -> Any:
        confirmation = await real_confirm(session, **kw)
        monkeypatch.setattr(agent_sessions_api, "declare", failing_declare)
        r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare"})
        assert r.status_code == 500, r.text
        monkeypatch.setattr(agent_sessions_api, "declare", real_declare)
        return confirmation

    monkeypatch.setattr(operator_end_svc, "confirm_declaration_listener", confirm_then_fail)
    resp = await _call(uds)
    assert resp.json()["result"] == "ended", resp.text
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare"})
    assert r.status_code == 409
    assert r.json()["details"] == {"field": "ended_at", "reason": "already_ended"}


async def test_declaration_committed_during_the_confirmation_is_seen_under_the_lock(
    client: AsyncClient,
    uds: AsyncClient,
    seeded: None,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #51 gate round 1, finding 1: a declaration that succeeds while
    step 7c waits lands after the unlocked pre-check read the row. The
    locked checks must see it (not the pre-check's snapshot), so the close
    is refused as not quiescent and nothing is written."""
    real_confirm = operator_end_svc.confirm_declaration_listener

    async def confirm_then_declare(session: AsyncSession, **kw: Any) -> Any:
        confirmation = await real_confirm(session, **kw)
        r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "declare"})
        assert r.status_code == 200, r.text
        return confirmation

    monkeypatch.setattr(operator_end_svc, "confirm_declaration_listener", confirm_then_declare)
    status, error_type, details = _err(await _call(uds))
    assert (status, error_type) == (409, "not_quiescent")
    assert details["signal"] == "liveness"
    row = await _row(db_session)
    assert row.ended_at is None and row.end_reason is None


async def test_contended_heartbeat_reads_the_clock_after_the_wait(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """PR #51 gate round 1, finding 2: the previous beat is 10 s old, and a
    holder of the row lock delays the heartbeat another 6 s, so the real gap
    crosses ``AVAILABILITY_GAP_S``. The heartbeat must read the clock after
    the wait: it records a time after the release and opens a new window."""
    from spirrow_conclair.services.listener_start import (
        DECLARATION_LISTENER,
        record_listener_heartbeat,
    )

    await _listener_started(session_factory, 3600, seen_ago=10.0)

    async def beat() -> None:
        async with session_factory() as s:
            await record_listener_heartbeat(s, DECLARATION_LISTENER, TEST_WRITER)
            await s.commit()

    async with session_factory() as holder:
        async with holder.begin():
            await holder.execute(
                text("SELECT 1 FROM listener_starts WHERE listener = 'declaration' FOR UPDATE")
            )
            pid = await _holder_pid(holder)
            task = asyncio.create_task(beat())
            sql = text(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND query ILIKE '%listener_starts%' "
                "AND CAST(:holder AS integer) = ANY(pg_blocking_pids(pid))"
            )
            for _ in range(200):
                assert not task.done(), "the heartbeat finished without waiting on the lock"
                async with session_factory() as probe:
                    if (await probe.scalar(sql, {"holder": pid}) or 0) >= 1:
                        break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the heartbeat never waited on the listener_starts lock")
            await asyncio.sleep(6.0)
            released = await holder.scalar(text("SELECT clock_timestamp()"))
    await task
    start, seen = await _listener_row(db_session)
    assert seen >= released
    assert start >= released, "the wait crossed the gap, so the window must restart"


@pytest.mark.parametrize(("after_s", "restarts"), [(15.0, False), (15.000001, True)])
async def test_heartbeat_gap_and_stored_time_use_one_clock_reading(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    after_s: float,
    restarts: bool,
) -> None:
    """PR #51 gate round 2, finding 1: the heartbeat reads the DB clock once
    and uses that reading both to judge the gap and as the stored
    ``last_seen_at``. Pinned at the 15 s boundary with a controlled reading:
    exactly 15 s keeps the window, one microsecond more restarts it at that
    same reading."""
    from datetime import timedelta

    from spirrow_conclair.services import listener_start as listener_svc

    await _listener_started(session_factory, 3600, seen_ago=1.0)
    start0, seen0 = await _listener_row(db_session)
    pinned = seen0 + timedelta(seconds=after_s)

    reads: list[Any] = []

    async def fixed_clock(_session: AsyncSession) -> Any:
        reads.append(pinned)
        return pinned

    monkeypatch.setattr(listener_svc, "_locked_clock", fixed_clock)
    async with session_factory() as s:
        await listener_svc.record_listener_heartbeat(
            s, listener_svc.DECLARATION_LISTENER, TEST_WRITER
        )
        await s.commit()
    db_session.expire_all()
    start, seen = await _listener_row(db_session)
    assert len(reads) == 1, "the gap and the stored time must come from one clock reading"
    assert seen == pinned
    assert start == (pinned if restarts else start0)
