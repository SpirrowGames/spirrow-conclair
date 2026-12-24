"""Relay-open guards through the real routes and the real DB.

spirrow-magickit/T-chatroom-relay-open-thread v2 Obj-1-3 / Obj-1-6 (msg-2309):
in a relay-opened thread (msg-001 carries a non-NULL ``relay_origin``) every
write path refuses a handoff to Fermi with 422 ``ForbiddenHandoff`` -- TCP
``/messages`` and ``/close``, the web form, the structured
``next_participant`` and a ``next: fermi`` body line. A thread that is not
relay-opened behaves as before. Migration 0019's decision index is pinned at
the bottom.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT = "relay-open-guards"
RELAYED = "T-RELAYED"
PLAIN = "T-PLAIN"


async def _open_plain(client: AsyncClient) -> None:
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads",
        json={"thread_id": PLAIN, "title": "t", "owner": "Bohr", "propose_content": "p"},
    )
    assert resp.status_code == 201, resp.text


async def _insert_relayed(session: AsyncSession) -> None:
    """A relay-opened thread, written the way only the server can write it."""
    async with session.begin():
        await session.execute(
            text(
                "INSERT INTO threads (project, thread_id, title, owner, status, "
                "created_at, created_by_msg, tags, last_msg_num) VALUES "
                "(:p, :t, 'relayed', 'Bohr', 'active', now(), 'msg-900', "
                "CAST('[\"relay-opened\"]' AS JSONB), 900)"
            ),
            {"p": PROJECT, "t": RELAYED},
        )
        await session.execute(
            text(
                "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, "
                "type, content, authenticated_principal, relay_origin) VALUES "
                "(:p, 'msg-900', :t, 'Bohr', now(), 'propose', 'p', 'tailnet:relay', "
                "CAST(:ro AS JSONB))"
            ),
            {
                "p": PROJECT,
                "t": RELAYED,
                "ro": '{"kind": "open", "project": "relay-open-guards", '
                '"thread_id": "T-O", "head_msg_id": "msg-001", "persona": "Bohr"}',
            },
        )


def _assert_forbidden(resp, via: str) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error_type"] == "ForbiddenHandoff"
    assert body["details"] == {"via": via}


@pytest.mark.asyncio
async def test_relayed_thread_refuses_fermi_on_every_tcp_path(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _insert_relayed(db_session)
    base = f"/v1/projects/{PROJECT}/threads/{RELAYED}"
    _assert_forbidden(
        await client.post(
            f"{base}/messages",
            json={"type": "report", "author": "Bohr", "content": "c", "next_participant": "Fermi"},
        ),
        "next_participant",
    )
    _assert_forbidden(
        await client.post(
            f"{base}/messages",
            json={"type": "report", "author": "Bohr", "content": "done\nnext: fermi"},
        ),
        "content",
    )
    _assert_forbidden(
        await client.post(
            f"{base}/close",
            json={"author": "Bohr", "summary_content": "done\nNEXT: Fermi"},
        ),
        "content",
    )
    # Anything else still posts.
    ok = await client.post(
        f"{base}/messages",
        json={"type": "report", "author": "Bohr", "content": "c\nNEXT: Bohr"},
    )
    assert ok.status_code == 201, ok.text


@pytest.mark.asyncio
async def test_relayed_thread_refuses_fermi_on_the_web_form(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _insert_relayed(db_session)
    resp = await client.post(
        f"/ui/projects/{PROJECT}/threads/{RELAYED}/messages",
        data={"type": "question", "author": "human", "content": "q\nNEXT: Fermi"},
    )
    # The form answers every domain error as a 200 flash partial
    # (web.routes._flash_response); what matters is that nothing was written.
    assert resp.status_code == 200, resp.text
    assert "ChatroomForbiddenHandoffError" in resp.text
    view = await client.get(f"/v1/projects/{PROJECT}/threads/{RELAYED}")
    assert [m["msg_id"] for m in view.json()["messages"]] == ["msg-900"]


@pytest.mark.asyncio
async def test_plain_thread_still_accepts_fermi(client: AsyncClient) -> None:
    await _open_plain(client)
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads/{PLAIN}/messages",
        json={
            "type": "report",
            "author": "Bohr",
            "content": "c\nNEXT: Fermi",
            "next_participant": "Fermi",
        },
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_tcp_routes_refuse_relay_opened_tag(client: AsyncClient) -> None:
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads",
        json={
            "thread_id": "T-TAG",
            "title": "t",
            "owner": "Bohr",
            "propose_content": "p",
            "tags": ["relay-opened"],
        },
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error_type"] == "ReservedTag"
    await _open_plain(client)
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads/{PLAIN}/messages",
        json={"type": "report", "author": "Bohr", "content": "c", "tags": ["relay-opened"]},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["error_type"] == "ReservedTag"


# --- migration 0019: one decision per open request --------------------------


async def _insert_decision(
    session: AsyncSession, msg_id: str, kind: str, origin_thread: str, request_msg_id: str
) -> None:
    await session.execute(
        text(
            "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, "
            "type, content, authenticated_principal, relay_origin) VALUES "
            "(:p, :m, :t, 'Bohr', now(), 'report', 'c', 'tailnet:approver', "
            "CAST(:ro AS JSONB))"
        ),
        {
            "p": PROJECT,
            "m": msg_id,
            "t": PLAIN,
            "ro": (
                f'{{"kind": "{kind}", "origin_project": "o", '
                f'"origin_thread": "{origin_thread}", "request_msg_id": "{request_msg_id}"}}'
            ),
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("approved-open", "approved-open"),
        ("approved-open", "open-rejected"),
        ("open-rejected", "approved-open"),
    ],
)
async def test_one_decision_per_request(
    client: AsyncClient, db_session: AsyncSession, first: str, second: str
) -> None:
    await _open_plain(client)
    async with db_session.begin():
        await _insert_decision(db_session, "msg-901", first, "T-A", "msg-003")
    with pytest.raises(IntegrityError, match="uq_messages_relay_open_decision"):
        async with db_session.begin():
            await _insert_decision(db_session, "msg-902", second, "T-A", "msg-003")


@pytest.mark.asyncio
async def test_same_request_number_in_another_origin_is_its_own_request(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """v2 Obj-1-1 / Obj-1-6: origins A and B both asking from msg-003."""
    await _open_plain(client)
    async with db_session.begin():
        await _insert_decision(db_session, "msg-901", "approved-open", "T-A", "msg-003")
        await _insert_decision(db_session, "msg-902", "approved-open", "T-B", "msg-003")
