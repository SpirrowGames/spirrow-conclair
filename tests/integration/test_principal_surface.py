"""The TCP surface refuses principal fields; migration 0013 holds its rules.

T-conclair-relay-principal-surface v1 §1 / §3 (msg-027). Only the UDS
principal app records ``authenticated_principal``, and only the server builds
``relay_origin``. Every TCP write route -- the three ``/v1`` writes and the
four ``/ui`` form posts -- refuses both keys with a 422, and a write that
does not carry them stores NULL in both columns.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

PROJECT = "principal-surface"


async def _open(client: AsyncClient, thread_id: str) -> None:
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads",
        json={
            "thread_id": thread_id,
            "title": "principal surface",
            "owner": "Bohr",
            "propose_content": "kickoff",
        },
    )
    assert resp.status_code == 201, resp.text


def _assert_refused(resp, fields: list[str]) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error_type"] == "PrincipalFieldForbidden"
    assert body["details"] == {"fields": fields}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["authenticated_principal", "relay_origin"])
async def test_v1_writes_refuse_principal_fields(client: AsyncClient, field: str) -> None:
    value = "google:a@example.com" if field == "authenticated_principal" else {"kind": "post"}
    _assert_refused(
        await client.post(
            f"/v1/projects/{PROJECT}/threads",
            json={
                "thread_id": "T-OPEN",
                "title": "t",
                "owner": "Bohr",
                "propose_content": "p",
                field: value,
            },
        ),
        [field],
    )
    await _open(client, "T-W")
    _assert_refused(
        await client.post(
            f"/v1/projects/{PROJECT}/threads/T-W/messages",
            json={"type": "report", "author": "Bohr", "content": "c", field: value},
        ),
        [field],
    )
    _assert_refused(
        await client.post(
            f"/v1/projects/{PROJECT}/threads/T-W/close",
            json={"summary_content": "s", "author": "Bohr", field: value},
        ),
        [field],
    )
    # Nothing was written by the refused calls: the open was refused, and
    # T-W still holds only its propose msg.
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-W")
    assert [m["type"] for m in view.json()["messages"]] == ["propose"]
    assert (await client.get(f"/v1/projects/{PROJECT}/threads/T-OPEN")).status_code == 404


@pytest.mark.asyncio
async def test_tcp_write_reads_back_null_principal(client: AsyncClient) -> None:
    await _open(client, "T-NULL")
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-NULL/messages",
        json={"type": "report", "author": "Bohr", "content": "c"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["msg"]["authenticated_principal"] is None
    assert resp.json()["msg"]["relay_origin"] is None
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-NULL")
    for msg in view.json()["messages"]:
        assert msg["authenticated_principal"] is None
        assert msg["relay_origin"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["authenticated_principal", "relay_origin"])
async def test_web_form_refuses_principal_fields(client: AsyncClient, field: str) -> None:
    await _open(client, "T-UI")
    posts = [
        (f"/ui/projects/{PROJECT}/control", {"state": "hold", "author": "human"}),
        (
            f"/ui/projects/{PROJECT}/threads",
            {"thread_id": "T-UI2", "title": "t", "owner": "human", "propose_content": "p"},
        ),
        (
            f"/ui/projects/{PROJECT}/threads/T-UI/messages",
            {"type": "question", "author": "human", "content": "c"},
        ),
        (
            f"/ui/projects/{PROJECT}/threads/T-UI/close",
            {"author": "Bohr", "summary_content": "s"},
        ),
    ]
    for url, data in posts:
        resp = await client.post(url, data={**data, field: "x"})
        assert resp.status_code == 422, (url, resp.text)
        assert "PrincipalFieldForbidden" in resp.text, url
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-UI")
    assert view.json()["thread"]["status"] != "resolved"
    assert [m["type"] for m in view.json()["messages"]] == ["propose"]


# --- migration 0013: constraints and the immutability trigger --------------


async def _insert_msg(
    session: AsyncSession,
    msg_id: str,
    thread_id: str,
    *,
    principal: str | None,
    relay_origin: str | None = None,
) -> None:
    await session.execute(
        text(
            "INSERT INTO messages (project, msg_id, thread_id, author, timestamp, "
            "type, content, authenticated_principal, relay_origin) VALUES "
            "(:p, :m, :t, 'Bohr', now(), 'report', 'c', :ap, CAST(:ro AS JSONB))"
        ),
        {"p": PROJECT, "m": msg_id, "t": thread_id, "ap": principal, "ro": relay_origin},
    )


@pytest.mark.asyncio
async def test_relay_origin_requires_principal(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _open(client, "T-DB")
    with pytest.raises(IntegrityError, match="messages_relay_origin_principal_check"):
        async with db_session.begin():
            await _insert_msg(
                # Since 0021 only kind 'post' may omit the principal (ruling
                # msg-365); every other kind still needs one.
                db_session, "msg-900", "T-DB", principal=None, relay_origin='{"kind": "open"}'
            )


@pytest.mark.asyncio
async def test_relay_post_unique_per_origin_head_target(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _open(client, "T-DB")
    # 0021: the key includes the origin project (relay_origin->>'project').
    origin = '{"kind": "post", "project": "p", "thread_id": "T-O", "head_msg_id": "msg-1"}'
    async with db_session.begin():
        await _insert_msg(db_session, "msg-901", "T-DB", principal="tailnet:r", relay_origin=origin)
    with pytest.raises(IntegrityError, match="uq_messages_relay_post"):
        async with db_session.begin():
            await _insert_msg(
                db_session, "msg-902", "T-DB", principal="tailnet:r", relay_origin=origin
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "references_threads = '[\"T-X\"]'::jsonb",
        "authenticated_principal = 'tailnet:other'",
        "relay_origin = '{\"kind\": \"post\"}'::jsonb",
    ],
)
async def test_trigger_freezes_principal_row(
    client: AsyncClient, db_session: AsyncSession, assignment: str
) -> None:
    await _open(client, "T-DB")
    async with db_session.begin():
        await _insert_msg(db_session, "msg-903", "T-DB", principal="tailnet:r")
    with pytest.raises(DBAPIError, match="immutable on a principal row"):
        async with db_session.begin():
            await db_session.execute(
                text(f"UPDATE messages SET {assignment} WHERE project = :p AND msg_id = 'msg-903'"),
                {"p": PROJECT},
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "assignment",
    [
        "authenticated_principal = 'tailnet:late'",
        "relay_origin = '{\"kind\": \"post\"}'::jsonb, authenticated_principal = 'tailnet:late'",
    ],
)
async def test_trigger_refuses_filling_in_null_principal(
    client: AsyncClient, db_session: AsyncSession, assignment: str
) -> None:
    await _open(client, "T-DB")
    with pytest.raises(DBAPIError, match="cannot be filled in later"):
        async with db_session.begin():
            await db_session.execute(
                # T-DB's only msg is its propose; msg ids are zero-padded
                # (`msg-001`), so select it by thread rather than by id.
                text(
                    f"UPDATE messages SET {assignment} "
                    "WHERE project = :p AND thread_id = 'T-DB'"
                ),
                {"p": PROJECT},
            )


@pytest.mark.asyncio
async def test_trigger_leaves_null_principal_rows_updatable(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _open(client, "T-DB")
    async with db_session.begin():
        await db_session.execute(
            text(
                "UPDATE messages SET references_threads = '[\"T-X\"]'::jsonb "
                "WHERE project = :p AND thread_id = 'T-DB'"
            ),
            {"p": PROJECT},
        )
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-DB")
    assert [m["references_threads"] for m in view.json()["messages"]] == [["T-X"]]
