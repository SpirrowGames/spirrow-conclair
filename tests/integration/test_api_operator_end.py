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
import copy
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spirrow_conclair.models import AgentSession, AgentSessionOperatorEnd
from spirrow_conclair.schemas.agent_session import DeclareAgentSessionRequest
from spirrow_conclair.schemas.operator_end import OperatorEndRequest
from spirrow_conclair.services import agent_session as agent_session_svc
from spirrow_conclair.services import operator_end as operator_end_svc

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
}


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


def _make_uds(*, checked: bool = True, **update: Any) -> Callable[[], AsyncClient]:
    """The principal app. ``checked=True`` stands in for the listener ``main``
    builds: it sets the startup flag ``main`` sets after the startup check,
    and puts the peer uid the peer-checked protocol would have verified into
    each request's ``scope["state"]`` (the real protocol does this on a real
    socket: tests/unit/test_operator_end_startup.py::
    test_listener_marks_a_verified_connection)."""
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import PEER_VERIFIED_STATE_KEY, create_principal_app

    settings = get_settings().model_copy(
        update={
            "relay_principal": RELAY,
            "principal_peer_uid": PEER_UID,
            "operator_end_grants": {OPERATOR: [HOST]},
            **update,
        }
    )
    app = create_principal_app(settings)
    if not checked:
        return lambda: AsyncClient(transport=ASGITransport(app=app), base_url="http://principal")
    app.state.operator_end_startup_checked = True

    async def listener(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = {
                **scope,
                "state": {**scope.get("state", {}), PEER_VERIFIED_STATE_KEY: PEER_UID},
            }
        await app(scope, receive, send)

    return lambda: AsyncClient(transport=ASGITransport(app=listener), base_url="http://principal")


@pytest.fixture
async def uds(client: AsyncClient) -> AsyncIterator[AsyncClient]:
    """The principal app with operator_end enabled for OPERATOR on HOST."""
    async with _make_uds()() as c:
        yield c


@pytest.fixture
async def seeded(client: AsyncClient) -> None:
    """An open loop row, and the msg the ruling names."""
    r = await client.put(f"/v1/agent_sessions/{UUID}", json={**LOOP, "kind": "start"})
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/v1/projects/{RULING_PROJECT}/threads",
        json={"thread_id": "T-r", "title": "r", "owner": "Bohr", "propose_content": "ruling"},
    )
    assert r.status_code == 201, r.text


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
    hook = {k: v for k, v in LOOP.items() if k != "mindwire_session_id"} | {"source": "hook"}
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
) -> None:
    async with session_factory() as first:
        async with first.begin():
            holder = await _holder_pid(first)
            result, _, _ = await operator_end_svc.operator_end(first, UUID, _req(), [HOST])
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
