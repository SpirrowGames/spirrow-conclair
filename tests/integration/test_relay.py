"""Relay route on the UDS principal app (T-conclair-relay-principal-surface).

msg-027 §4 / §6 as amended by msg-029 and msg-031. Every refusal below has
its own test; races are interleaved with a seam placed *in front of* the
lock (see ``_install_lock_seam``), the same placement rule
``test_api_double_close_race.py`` explains.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.api import messages as messages_mod

PROJECT = "relay-proj"
RELAY = "tailnet:magickit-relay"
HUMAN = "google:human@example.com"


@pytest.fixture
async def uds(client: AsyncClient) -> AsyncIterator[AsyncClient]:
    """The principal app, sharing the engine `client` initialised."""
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    settings = get_settings().model_copy(
        update={"relay_principal": RELAY, "relay_reference_authorizers": [HUMAN]}
    )
    app = create_principal_app(settings)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://principal"
    ) as c:
        yield c


async def _open(client: AsyncClient, thread_id: str) -> None:
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads",
        json={
            "thread_id": thread_id,
            "title": thread_id,
            "owner": "Bohr",
            "propose_content": "kickoff",
        },
    )
    assert resp.status_code == 201, resp.text


async def _uds_post(
    uds: AsyncClient,
    thread_id: str,
    *,
    refs: list[str],
    next_participant: str | None = "Bohr",
    principal: str = HUMAN,
) -> str:
    resp = await uds.post(
        f"/v1/projects/{PROJECT}/threads/{thread_id}/messages",
        json={
            "type": "answer",
            "author": "Heisenberg",
            "content": "please relay",
            "references_threads": refs,
            "next_participant": next_participant,
            "authenticated_principal": principal,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["msg"]["msg_id"]


async def _setup(
    client: AsyncClient, uds: AsyncClient, origin: str = "T-O", target: str = "T-T"
) -> str:
    await _open(client, origin)
    if target != origin:
        await _open(client, target)
    return await _uds_post(uds, origin, refs=[target])


def _relay_body(head: str, *, target: str = "T-T", **over: Any) -> dict[str, Any]:
    body = {
        "head_msg_id": head,
        "persona": "Bohr",
        "target": target,
        "content": "relayed text",
        "authenticated_principal": RELAY,
    }
    body.update(over)
    return body


async def _relay(uds: AsyncClient, head: str, *, origin: str = "T-O", **kw: Any):  # type: ignore[no-untyped-def]
    return await uds.post(
        f"/v1/projects/{PROJECT}/threads/{origin}/relay", json=_relay_body(head, **kw)
    )


def _refused(resp, status: int, code: str) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == status, resp.text
    assert resp.json()["error_type"] == code, resp.text


# --- the accepted path ------------------------------------------------------


@pytest.mark.asyncio
async def test_relay_writes_one_report_with_header(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    resp = await _relay(uds, head)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    expected_origin = {
        "kind": "post",
        "project": PROJECT,
        "thread_id": "T-O",
        "head_msg_id": head,
        "persona": "Bohr",
    }
    assert body["target"] == "T-T"
    assert body["relay_origin"] == expected_origin

    view = (await client.get(f"/v1/projects/{PROJECT}/threads/T-T")).json()
    msg = next(m for m in view["messages"] if m["msg_id"] == body["msg_id"])
    assert msg["type"] == "report"
    assert msg["author"] == "Bohr"
    assert msg["authenticated_principal"] == RELAY
    assert msg["relay_origin"] == expected_origin
    assert msg["role"] is None and msg["next_participant"] is None
    assert msg["references_threads"] == []
    first, rest = msg["content"].split("\n", 1)
    assert first == f"<!-- mindwire:relay v1 origin={PROJECT}/T-O head={head} persona=Bohr -->"
    assert rest == "relayed text"

    # The principal read back matches the surface that wrote each msg.
    origin_view = (await client.get(f"/v1/projects/{PROJECT}/threads/T-O")).json()
    by_id = {m["msg_id"]: m for m in origin_view["messages"]}
    propose = next(m for m in origin_view["messages"] if m["type"] == "propose")
    assert propose["authenticated_principal"] is None  # TCP open
    assert by_id[head]["authenticated_principal"] == HUMAN  # UDS post


# --- refusals before the transaction ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", ["Heisenberg", "bohr", "BOHR", "Einstein"])
async def test_only_bohr_may_relay(client: AsyncClient, uds: AsyncClient, persona: str) -> None:
    head = await _setup(client, uds)
    _refused(await _relay(uds, head, persona=persona), 403, "RelayRoleNotAllowed")


@pytest.mark.asyncio
async def test_any_principal_may_relay(client: AsyncClient, uds: AsyncClient) -> None:
    """Ruling msg-365 / X-5a: the caller's principal is not checked; it is stored."""
    head = await _setup(client, uds)
    resp = await _relay(uds, head, authenticated_principal=HUMAN)
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_relay_without_principal_stores_null(
    client: AsyncClient, uds: AsyncClient, db_session: AsyncSession
) -> None:
    """X-5a: an unauthenticated relay post is accepted and stores NULL, not a fixed value."""
    head = await _setup(client, uds)
    body = _relay_body(head)
    del body["authenticated_principal"]
    resp = await uds.post(f"/v1/projects/{PROJECT}/threads/T-O/relay", json=body)
    assert resp.status_code == 201, resp.text
    async with db_session.begin():
        stored = (
            await db_session.execute(
                text(
                    "SELECT authenticated_principal, relay_origin->>'kind' FROM messages "
                    "WHERE project = :p AND msg_id = :m"
                ),
                {"p": PROJECT, "m": resp.json()["msg_id"]},
            )
        ).one()
    assert stored == (None, "post")


@pytest.mark.asyncio
async def test_empty_relay_principal_does_not_refuse_relay(client: AsyncClient) -> None:
    """X-5a: relay_principal no longer gates the relay post."""
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    app = create_principal_app(
        get_settings().model_copy(
            update={"relay_principal": "", "relay_reference_authorizers": [HUMAN]}
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as u:
        head = await _setup(client, u)
        resp = await _relay(u, head)
        assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_empty_reference_authorizers_refuse_every_relay(client: AsyncClient) -> None:
    """X-6: an empty relay_reference_authorizers refuses every relay post."""
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    app = create_principal_app(
        get_settings().model_copy(
            update={"relay_principal": RELAY, "relay_reference_authorizers": []}
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as u:
        head = await _setup(client, u)
        _refused(await _relay(u, head), 403, "RelayTargetNotReferenced")


@pytest.mark.asyncio
async def test_reference_from_non_authorizer_does_not_count(
    client: AsyncClient, uds: AsyncClient
) -> None:
    """X-6: a reference written by a principal outside the list is not permission."""
    await _open(client, "T-O")
    await _open(client, "T-T")
    head = await _uds_post(uds, "T-O", refs=["T-T"], principal="tailnet:someone-else")
    _refused(await _relay(uds, head), 403, "RelayTargetNotReferenced")


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["x mindwire:relay y", "<!-- MINDWIRE:RELAY v1 -->"])
async def test_marker_in_body_refused(client: AsyncClient, uds: AsyncClient, content: str) -> None:
    head = await _setup(client, uds)
    _refused(await _relay(uds, head, content=content), 422, "RelayMarkerInBody")


@pytest.mark.asyncio
async def test_identifier_with_newline_refused(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    _refused(await _relay(uds, head, target="T-T\n"), 422, "RelayIdentifierNotRepresentable")


# --- refusals under the lock -------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_origin_is_404(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    resp = await _relay(uds, head, origin="T-NOPE")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_stale_head_refused(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    await _uds_post(uds, "T-O", refs=["T-T"])
    _refused(await _relay(uds, head), 409, "RelayStaleHead")


@pytest.mark.asyncio
@pytest.mark.parametrize("next_participant", ["bohr", "Heisenberg", None])
async def test_not_your_turn_refused(
    client: AsyncClient, uds: AsyncClient, next_participant: str | None
) -> None:
    await _open(client, "T-O")
    await _open(client, "T-T")
    head = await _uds_post(uds, "T-O", refs=["T-T"], next_participant=next_participant)
    _refused(await _relay(uds, head), 409, "RelayNotYourTurn")


@pytest.mark.asyncio
async def test_terminal_origin_refused(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    closed = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-O/close",
        json={"summary_content": "done", "author": "Bohr"},
    )
    assert closed.status_code == 201, closed.text
    _refused(await _relay(uds, head), 409, "RelayOriginTerminal")


@pytest.mark.asyncio
async def test_terminal_target_refused(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    closed = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-T/close",
        json={"summary_content": "done", "author": "Bohr"},
    )
    assert closed.status_code == 201, closed.text
    _refused(await _relay(uds, head), 409, "ChatroomThreadResolvedError")


@pytest.mark.asyncio
async def test_reference_from_null_principal_msg_does_not_count(
    client: AsyncClient, uds: AsyncClient
) -> None:
    await _open(client, "T-O")
    await _open(client, "T-T")
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-O/messages",
        json={
            "type": "answer",
            "author": "Heisenberg",
            "content": "tcp",
            "references_threads": ["T-T"],
            "next_participant": "Bohr",
        },
    )
    assert resp.status_code == 201, resp.text
    _refused(await _relay(uds, resp.json()["msg"]["msg_id"]), 403, "RelayTargetNotReferenced")


@pytest.mark.asyncio
async def test_reference_from_relay_principal_does_not_count(
    client: AsyncClient, uds: AsyncClient, db_session: AsyncSession
) -> None:
    """The UDS routes refuse the relay principal, so plant such a row directly."""
    await _open(client, "T-O")
    await _open(client, "T-T")
    async with db_session.begin():
        await db_session.execute(
            text(
                "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, type, "
                "content, references_threads, next_participant, authenticated_principal) "
                "VALUES (:p, 'msg-50', 'T-O', 'Heisenberg', now(), 'answer', 'c', "
                "'[\"T-T\"]'::jsonb, 'Bohr', :ap)"
            ),
            {"p": PROJECT, "ap": RELAY},
        )
    _refused(await _relay(uds, "msg-50"), 403, "RelayTargetNotReferenced")


@pytest.mark.asyncio
async def test_reference_from_relay_msg_does_not_count(
    client: AsyncClient, uds: AsyncClient, db_session: AsyncSession
) -> None:
    """A relay msg's references are not permission (relay_origin IS NOT NULL)."""
    await _open(client, "T-O")
    await _open(client, "T-T")
    head = await _uds_post(uds, "T-O", refs=[])
    async with db_session.begin():
        await db_session.execute(
            text(
                "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, type, "
                "content, references_threads, authenticated_principal, relay_origin) "
                "VALUES (:p, 'msg-60', 'T-O', 'Bohr', now(), 'report', 'c', "
                "'[\"T-T\"]'::jsonb, :ap, "
                "'{\"kind\": \"post\", \"project\": \"p\", \"thread_id\": \"T-X\", \"head_msg_id\": \"msg-1\"}'::jsonb)"
            ),
            {"p": PROJECT, "ap": HUMAN},
        )
    # msg-60 is a relay row, so the head is still `head`.
    _refused(await _relay(uds, head), 403, "RelayTargetNotReferenced")


@pytest.mark.asyncio
async def test_relay_into_origin_itself(client: AsyncClient, uds: AsyncClient) -> None:
    """msg-029 Obj-1-2: no special case; M-3 d decides, and the head is unchanged."""
    await _open(client, "T-O")
    await _open(client, "T-T")
    head = await _uds_post(uds, "T-O", refs=["T-T"])
    _refused(await _relay(uds, head, target="T-O"), 403, "RelayTargetNotReferenced")

    head2 = await _uds_post(uds, "T-O", refs=["T-O", "T-T"])
    ok = await _relay(uds, head2, target="T-O")
    assert ok.status_code == 201, ok.text
    # The relay row does not become the head: relaying head2 elsewhere works.
    assert (await _relay(uds, head2, target="T-T")).status_code == 201


# --- duplicates --------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_returns_first_msg_id(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    first = await _relay(uds, head)
    assert first.status_code == 201
    second = await _relay(uds, head)
    _refused(second, 409, "RelayDuplicate")
    assert second.json()["details"]["msg_id"] == first.json()["msg_id"]


@pytest.mark.asyncio
async def test_same_head_other_target_passes(client: AsyncClient, uds: AsyncClient) -> None:
    await _open(client, "T-O")
    await _open(client, "T-T")
    await _open(client, "T-U")
    head = await _uds_post(uds, "T-O", refs=["T-T", "T-U"])
    assert (await _relay(uds, head)).status_code == 201
    assert (await _relay(uds, head, target="T-U")).status_code == 201


@pytest.mark.asyncio
async def test_concurrent_duplicates_one_wins(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _setup(client, uds)
    results = await asyncio.gather(*(_relay(uds, head) for _ in range(4)))
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 409, 409, 409], [r.text for r in results]


# --- the UDS write surface ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [None, "", "google:x\n", "github:x"])
async def test_uds_write_requires_principal(
    client: AsyncClient, uds: AsyncClient, principal: str | None
) -> None:
    await _open(client, "T-O")
    body: dict[str, Any] = {"type": "answer", "author": "Heisenberg", "content": "c"}
    if principal is not None:
        body["authenticated_principal"] = principal
    resp = await uds.post(f"/v1/projects/{PROJECT}/threads/T-O/messages", json=body)
    _refused(resp, 422, "PrincipalInvalid")


@pytest.mark.asyncio
async def test_relay_principal_cannot_use_normal_routes(
    client: AsyncClient, uds: AsyncClient
) -> None:
    await _open(client, "T-O")
    resp = await uds.post(
        f"/v1/projects/{PROJECT}/threads/T-O/messages",
        json={
            "type": "answer",
            "author": "Bohr",
            "content": "c",
            "references_threads": ["T-O"],
            "authenticated_principal": RELAY,
        },
    )
    _refused(resp, 403, "RelayPrincipalScope")
    _refused(
        await uds.post(
            f"/v1/projects/{PROJECT}/threads",
            json={
                "thread_id": "T-N",
                "title": "t",
                "owner": "Bohr",
                "propose_content": "p",
                "authenticated_principal": RELAY,
            },
        ),
        403,
        "RelayPrincipalScope",
    )
    _refused(
        await uds.post(
            f"/v1/projects/{PROJECT}/threads/T-O/close",
            json={"summary_content": "s", "author": "Bohr", "authenticated_principal": RELAY},
        ),
        403,
        "RelayPrincipalScope",
    )


@pytest.mark.asyncio
async def test_uds_open_and_close_record_principal(client: AsyncClient, uds: AsyncClient) -> None:
    opened = await uds.post(
        f"/v1/projects/{PROJECT}/threads",
        json={
            "thread_id": "T-U",
            "title": "t",
            "owner": "Bohr",
            "propose_content": "p",
            "authenticated_principal": HUMAN,
        },
    )
    assert opened.status_code == 201, opened.text
    assert opened.json()["msg"]["authenticated_principal"] == HUMAN
    closed = await uds.post(
        f"/v1/projects/{PROJECT}/threads/T-U/close",
        json={"summary_content": "s", "author": "Bohr", "authenticated_principal": HUMAN},
    )
    assert closed.status_code == 201, closed.text
    assert closed.json()["decide_msg"]["authenticated_principal"] == HUMAN


# --- races -------------------------------------------------------------------


class _LockSeam:
    """Pause the first ``lock_thread`` caller *before* it locks.

    The relay has fetched both rows (existence only) and holds no lock while
    paused, so a competitor can commit; then the relay resumes and locks.
    This is exactly the ordering msg-028 asked to pin: fetched -> competitor
    commits -> lock.
    """

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0


def _install_lock_seam(monkeypatch: pytest.MonkeyPatch) -> _LockSeam:
    real = messages_mod.lock_thread
    seam = _LockSeam()

    async def wrapped(session, thread):  # type: ignore[no-untyped-def]
        seam.calls += 1
        if seam.calls == 1:
            seam.entered.set()
            await seam.release.wait()
        return await real(session, thread)

    monkeypatch.setattr(messages_mod, "lock_thread", wrapped)
    return seam


@pytest.mark.asyncio
async def test_close_commits_between_fetch_and_lock(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordering a non-reloading lock gets wrong: relay must see `resolved`.

    With ``lock_thread`` swapped for a lock that does not reload attributes,
    this is the test expected to go red (msg-031 Obj-3-1).
    """
    head = await _setup(client, uds)
    seam = _install_lock_seam(monkeypatch)
    relay_task = asyncio.create_task(_relay(uds, head))
    await asyncio.wait_for(seam.entered.wait(), 10)
    closed = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-O/close",
        json={"summary_content": "done", "author": "Bohr"},
    )
    assert closed.status_code == 201, closed.text
    seam.release.set()
    _refused(await asyncio.wait_for(relay_task, 10), 409, "RelayOriginTerminal")


@pytest.mark.asyncio
async def test_post_commits_between_fetch_and_lock(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new origin msg committed before the lock makes the head stale.

    This pins that the head is read by SQL issued after the lock, not that
    ORM attributes are reloaded: with a non-reloading lock it is expected to
    stay green (msg-031 Obj-3-1).
    """
    head = await _setup(client, uds)
    seam = _install_lock_seam(monkeypatch)
    relay_task = asyncio.create_task(_relay(uds, head))
    await asyncio.wait_for(seam.entered.wait(), 10)
    posted = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-O/messages",
        json={"type": "answer", "author": "Heisenberg", "content": "newer"},
    )
    assert posted.status_code == 201, posted.text
    seam.release.set()
    _refused(await asyncio.wait_for(relay_task, 10), 409, "RelayStaleHead")


@pytest.mark.asyncio
async def test_relay_first_then_close_both_succeed(
    client: AsyncClient, uds: AsyncClient
) -> None:
    head = await _setup(client, uds)
    assert (await _relay(uds, head)).status_code == 201
    closed = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-O/close",
        json={"summary_content": "done", "author": "Bohr"},
    )
    assert closed.status_code == 201, closed.text


@pytest.mark.asyncio
async def test_opposite_direction_relays_do_not_deadlock(
    client: AsyncClient, uds: AsyncClient
) -> None:
    await _open(client, "T-A")
    await _open(client, "T-B")
    head_a = await _uds_post(uds, "T-A", refs=["T-B"])
    head_b = await _uds_post(uds, "T-B", refs=["T-A"])
    results = await asyncio.wait_for(
        # Fresh coroutines per call: repeating one coroutine object makes
        # gather await it once and copy the result (measured on CI, #43).
        asyncio.gather(
            *[
                _relay(uds, head_a, origin="T-A", target="T-B")
                if i % 2 == 0
                else _relay(uds, head_b, origin="T-B", target="T-A")
                for i in range(6)
            ]
        ),
        30,
    )
    # Per direction: one 201, the rest duplicates. No 500 (deadlock = 40P01).
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 201, 409, 409, 409, 409], [r.text for r in results]


# ----- X-5b / Obj-4-1: the principal CHECK and the immutability trigger -----

_INSERT_RELAY_ROW = (
    "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, type, "
    "content, references_threads, authenticated_principal, relay_origin) "
    "VALUES (:p, :m, 'T-O', 'Bohr', now(), 'report', 'c', '[]'::jsonb, :ap, "
    "CAST(:ro AS jsonb))"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relay_origin",
    [
        '{"thread_id": "T-X", "head_msg_id": "msg-1"}',  # kind missing
        '{"kind": null, "thread_id": "T-X", "head_msg_id": "msg-1"}',  # JSON null
        '{"kind": "open", "project": "p", "thread_id": "T-X"}',
        '{"kind": "approved-open", "origin_project": "p", "origin_thread": "T-X"}',
        '{"kind": "open-rejected", "origin_project": "p", "origin_thread": "T-X"}',
        '{"kind": "POST", "thread_id": "T-X", "head_msg_id": "msg-1"}',
    ],
)
async def test_principal_check_refuses_unauthenticated_non_post(
    client: AsyncClient, db_session: AsyncSession, relay_origin: str
) -> None:
    """Obj-4-1: only kind = 'post' may omit the principal; NULL kind does not slip through."""
    from sqlalchemy.exc import IntegrityError

    await _open(client, "T-O")
    with pytest.raises(IntegrityError, match="messages_relay_origin_principal_check"):
        async with db_session.begin():
            await db_session.execute(
                text(_INSERT_RELAY_ROW),
                {"p": PROJECT, "m": "msg-70", "ap": None, "ro": relay_origin},
            )


@pytest.mark.asyncio
async def test_principal_check_accepts_unauthenticated_post(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _open(client, "T-O")
    async with db_session.begin():
        await db_session.execute(
            text(_INSERT_RELAY_ROW),
            {
                "p": PROJECT,
                "m": "msg-71",
                "ap": None,
                "ro": '{"kind": "post", "project": "p", "thread_id": "T-X", '
                '"head_msg_id": "msg-1", "persona": "Bohr"}',
            },
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "relay_origin = NULL",
        "relay_origin = '{\"kind\": \"open\"}'::jsonb",
        "references_threads = '[\"T-T\"]'::jsonb",
    ],
)
async def test_principal_less_relay_row_is_immutable(
    client: AsyncClient, db_session: AsyncSession, assignment: str
) -> None:
    """X-5b: the relay mark of a principal-less row cannot be removed or changed."""
    from sqlalchemy.exc import DBAPIError

    await _open(client, "T-O")
    async with db_session.begin():
        await db_session.execute(
            text(_INSERT_RELAY_ROW),
            {
                "p": PROJECT,
                "m": "msg-72",
                "ap": None,
                "ro": '{"kind": "post", "project": "p", "thread_id": "T-X", '
                '"head_msg_id": "msg-1", "persona": "Bohr"}',
            },
        )
    with pytest.raises(DBAPIError, match="immutable"):
        async with db_session.begin():
            await db_session.execute(
                text(f"UPDATE messages SET {assignment} WHERE project = :p AND msg_id = 'msg-72'"),
                {"p": PROJECT},
            )


@pytest.mark.asyncio
async def test_ordinary_row_cannot_gain_relay_mark(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Obj-4-2: a NULL relay_origin cannot be filled in later (0013's second guard, kept)."""
    from sqlalchemy.exc import DBAPIError

    await _open(client, "T-O")
    with pytest.raises(DBAPIError, match="cannot be filled in later"):
        async with db_session.begin():
            await db_session.execute(
                text(
                    "UPDATE messages SET relay_origin = "
                    "'{\"kind\": \"post\"}'::jsonb "
                    "WHERE project = :p AND thread_id = 'T-O'"
                ),
                {"p": PROJECT},
            )


# ----- X-1 / X-3 / X-7: cross-project target and the per-head limit -----

OTHER = "relay-other"


async def _open_in(client: AsyncClient, project: str, thread_id: str) -> None:
    resp = await client.post(
        f"/v1/projects/{project}/threads",
        json={
            "thread_id": thread_id,
            "title": thread_id,
            "owner": "Bohr",
            "propose_content": "kickoff",
        },
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_project_qualified_target_is_relayed(client: AsyncClient, uds: AsyncClient) -> None:
    await _open(client, "T-O")
    await _open_in(client, OTHER, "T-T")
    head = await _uds_post(uds, "T-O", refs=[f"{OTHER}/T-T"])
    resp = await _relay(uds, head, target=f"{OTHER}/T-T")
    assert resp.status_code == 201, resp.text
    view = (await client.get(f"/v1/projects/{OTHER}/threads/T-T")).json()
    msg = next(m for m in view["messages"] if m["msg_id"] == resp.json()["msg_id"])
    assert msg["relay_origin"]["project"] == PROJECT
    assert msg["content"].split("\n", 1)[0] == (
        f"<!-- mindwire:relay v1 origin={PROJECT}/T-O head={head} persona=Bohr -->"
    )


@pytest.mark.asyncio
async def test_bare_reference_does_not_authorise_other_project(
    client: AsyncClient, uds: AsyncClient
) -> None:
    """Advisory 3: a bare ``T-T`` names the origin's project, not ``OTHER/T-T``."""
    await _open(client, "T-O")
    await _open(client, "T-T")
    await _open_in(client, OTHER, "T-T")
    head = await _uds_post(uds, "T-O", refs=["T-T"])
    _refused(await _relay(uds, head, target=f"{OTHER}/T-T"), 403, "RelayTargetNotReferenced")
    # ...while the qualified form of the same-project thread equals the bare one.
    resp = await _relay(uds, head, target=f"{PROJECT}/T-T")
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_reference_to_unknown_project_refused(client: AsyncClient, uds: AsyncClient) -> None:
    await _open(client, "T-O")
    resp = await uds.post(
        f"/v1/projects/{PROJECT}/threads/T-O/messages",
        json={
            "type": "answer",
            "author": "Heisenberg",
            "content": "c",
            "references_threads": ["no-such-project/T-T"],
            "authenticated_principal": HUMAN,
        },
    )
    assert resp.status_code >= 400, resp.text


@pytest.mark.asyncio
async def test_fourth_relay_of_one_head_refused(client: AsyncClient, uds: AsyncClient) -> None:
    """X-7: distinct targets, same head -> three succeed, the fourth is refused."""
    await _open(client, "T-O")
    targets = ["T-1", "T-2", "T-3", "T-4"]
    for t in targets:
        await _open_in(client, OTHER, t)
    head = await _uds_post(uds, "T-O", refs=[f"{OTHER}/{t}" for t in targets])
    for t in targets[:3]:
        resp = await _relay(uds, head, target=f"{OTHER}/{t}")
        assert resp.status_code == 201, resp.text
    _refused(await _relay(uds, head, target=f"{OTHER}/T-4"), 409, "RelayTurnLimit")


@pytest.mark.asyncio
async def test_concurrent_relays_of_one_head_capped(client: AsyncClient, uds: AsyncClient) -> None:
    """X-7: sent at once, at most three succeed."""
    await _open(client, "T-O")
    targets = [f"T-c{i}" for i in range(5)]
    for t in targets:
        await _open_in(client, OTHER, t)
    head = await _uds_post(uds, "T-O", refs=[f"{OTHER}/{t}" for t in targets])
    results = await asyncio.gather(
        *(_relay(uds, head, target=f"{OTHER}/{t}") for t in targets)
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [201, 201, 201, 409, 409], [r.text for r in results]
    assert all(
        r.json()["error_type"] == "RelayTurnLimit" for r in results if r.status_code == 409
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relay_origin",
    [
        '{"kind": "post", "thread_id": "T-X", "head_msg_id": "msg-1"}',  # project missing
        '{"kind": "post", "project": null, "thread_id": "T-X", "head_msg_id": "msg-1"}',
    ],
)
async def test_relay_post_requires_origin_project(
    client: AsyncClient, db_session: AsyncSession, relay_origin: str
) -> None:
    """PR #57 gate #1: a post without origin project would escape the unique key."""
    from sqlalchemy.exc import IntegrityError

    await _open(client, "T-O")
    with pytest.raises(IntegrityError, match="messages_relay_post_project_check"):
        async with db_session.begin():
            await db_session.execute(
                text(_INSERT_RELAY_ROW),
                {"p": PROJECT, "m": "msg-73", "ap": HUMAN, "ro": relay_origin},
            )


# ----- X-4 (msg-389 item 1): opposite-direction relays across projects -----


async def _uds_post_in(uds: AsyncClient, project: str, thread_id: str, *, refs: list[str]) -> str:
    resp = await uds.post(
        f"/v1/projects/{project}/threads/{thread_id}/messages",
        json={
            "type": "answer",
            "author": "Heisenberg",
            "content": "please relay",
            "references_threads": refs,
            "next_participant": "Bohr",
            "authenticated_principal": HUMAN,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["msg"]["msg_id"]


async def _relay_in(
    uds: AsyncClient, project: str, origin: str, head: str, target: str
) -> Response:
    return await uds.post(
        f"/v1/projects/{project}/threads/{origin}/relay",
        json=_relay_body(head, target=target),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("thread_a", "thread_b"), [("T-1", "T-2"), ("T-X", "T-X")])
async def test_cross_project_opposite_direction_relays_do_not_deadlock(
    client: AsyncClient,
    uds: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    thread_a: str,
    thread_b: str,
) -> None:
    """``PROJECT/thread_a -> OTHER/thread_b`` and the reverse, at the same time.

    Each request runs in its own session (the route's ``SessionDep``). A
    two-party barrier placed in front of each request's first
    ``lock_thread`` call holds both until both have opened their transaction
    and fetched their rows, so neither has locked anything when the other
    starts locking. What the test shows: both relays return 201 within the
    timeout, and none fails with a server error (a Postgres deadlock, 40P01,
    surfaces as 500). The barrier cannot force the two acquisitions to
    interleave (one request may take both locks before the other takes its
    first), so the lock order is pinned separately: the wrapper records the
    ``(project, thread_id)`` each session asks ``lock_thread`` for, and every
    session's sequence (first occurrences) must be ascending. The
    ``(T-X, T-X)`` case shows that both directions complete, and lock in
    ascending order, when the two threads share an id.
    """
    await _open(client, thread_a)
    await _open_in(client, OTHER, thread_b)
    head_a = await _uds_post_in(uds, PROJECT, thread_a, refs=[f"{OTHER}/{thread_b}"])
    head_b = await _uds_post_in(uds, OTHER, thread_b, refs=[f"{PROJECT}/{thread_a}"])

    real = messages_mod.lock_thread
    barrier = asyncio.Barrier(2)
    seen: dict[int, list[tuple[str, str]]] = {}

    async def wrapped(session, thread):  # type: ignore[no-untyped-def]
        if id(session) not in seen:
            seen[id(session)] = []
            await asyncio.wait_for(barrier.wait(), 10)
        key = (thread.project, thread.thread_id)
        if key not in seen[id(session)]:
            seen[id(session)].append(key)
        return await real(session, thread)

    monkeypatch.setattr(messages_mod, "lock_thread", wrapped)

    results = await asyncio.wait_for(
        asyncio.gather(
            _relay_in(uds, PROJECT, thread_a, head_a, f"{OTHER}/{thread_b}"),
            _relay_in(uds, OTHER, thread_b, head_b, f"{PROJECT}/{thread_a}"),
        ),
        30,
    )
    assert [r.status_code for r in results] == [201, 201], [r.text for r in results]
    assert len(seen) == 2  # both requests reached the barrier in their own session
    expected = sorted([(PROJECT, thread_a), (OTHER, thread_b)])
    for order in seen.values():
        assert order == expected, seen
