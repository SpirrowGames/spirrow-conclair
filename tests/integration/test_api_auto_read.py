"""Automatic read cursor advance and read-all (PR2).

T-identity-required-and-auto-read-cursor: ruling msg-061 D-3 / D-4, design
v1 §3-§4 (msg-062) as amended by v2 §3-§4 / §5 (msg-064); scope msg-083 /
msg-085.

The registry copy starts empty in every test (conftest resets it), so
``_register`` is what makes an identity eligible for a cursor at all. Posts
by ``alice`` / ``bob`` -- never registered here -- move no cursor, which keeps
each test's cursor movement down to the identity it is about.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spirrow_conclair.exceptions import ChatroomIntegrityError
from spirrow_conclair.services import read_cursor as read_cursor_svc
from spirrow_conclair.services.msg_id_allocator import format_msg_id

SF = async_sessionmaker[AsyncSession]


async def _register(client: AsyncClient, *names: str, generation: int = 1) -> None:
    r = await client.put(
        "/v1/identities", json={"generation": generation, "names": list(names)}
    )
    assert r.status_code == 200, r.text


async def _open(client: AsyncClient, thread_id: str = "T-1", owner: str = "alice") -> None:
    r = await client.post(
        "/v1/projects/p/threads",
        json={"thread_id": thread_id, "title": "t", "owner": owner, "propose_content": "x"},
    )
    assert r.status_code == 201, r.text


async def _post(
    client: AsyncClient, thread_id: str = "T-1", author: str = "bob", **body: Any
) -> dict:
    r = await client.post(
        f"/v1/projects/p/threads/{thread_id}/messages",
        json={"type": "report", "author": author, "content": "c", **body},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _close(client: AsyncClient, thread_id: str = "T-1", author: str = "alice") -> None:
    r = await client.post(
        f"/v1/projects/p/threads/{thread_id}/close",
        json={"author": author, "summary_content": "done"},
    )
    assert r.status_code == 201, r.text


async def _get(client: AsyncClient, thread_id: str = "T-1", **params: Any) -> dict:
    r = await client.get(f"/v1/projects/p/threads/{thread_id}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _cursor(sf: SF, identity: str, thread_id: str = "T-1") -> str | None:
    async with sf() as s:
        return await s.scalar(
            text(
                "SELECT last_read_msg_id FROM actor_read_cursors "
                "WHERE project='p' AND identity_name=:i AND thread_id=:t"
            ),
            {"i": identity, "t": thread_id},
        )


async def _cursor_rows(sf: SF) -> int:
    async with sf() as s:
        return int(await s.scalar(text("SELECT count(*) FROM actor_read_cursors")) or 0)


async def _events(sf: SF, action: str) -> list[dict]:
    async with sf() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT actor, thread_id, msg_id, details FROM chatroom_events "
                    "WHERE project='p' AND action=:a ORDER BY id"
                ),
                {"a": action},
            )
        ).mappings().all()
    return [dict(r) for r in rows]


# --- get_thread (D-3) -----------------------------------------------------


async def test_full_read_advances_to_the_last_returned_msg(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    await _post(client)

    await _get(client, identity_name="Bohr")

    assert await _cursor(session_factory, "Bohr") == "msg-003"
    events = await _events(session_factory, "mark_read")
    assert len(events) == 1
    assert events[0]["actor"] == "Bohr"
    assert events[0]["details"] == {"observed_from": None, "to": "msg-003", "via": "get_thread"}


async def test_observed_from_is_what_the_writer_read_not_the_replaced_row(
    client: AsyncClient, session_factory: SF
) -> None:
    """PR #45 gate round 1: a writer that read msg-001, then lost the
    position to a concurrent advance to msg-002, still moves the cursor to
    msg-003 -- and its event says what it observed (msg-001), under a name
    that does not claim msg-001 was the row it replaced. No ``from`` key."""
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    await _post(client)
    async with session_factory() as s:
        await s.execute(
            text(
                "INSERT INTO actor_read_cursors "
                "(project, identity_name, thread_id, last_read_msg_id, updated_at) "
                "VALUES ('p', 'Bohr', 'T-1', 'msg-002', now())"
            )
        )
        await s.commit()

    async with session_factory() as s:
        async with s.begin():
            moved = await read_cursor_svc.advance_cursor(
                s,
                project="p",
                identity="Bohr",
                thread_id="T-1",
                target_msg_id="msg-003",
                prev="msg-001",  # what this writer read before msg-002 landed
                via="get_thread",
            )

    assert moved is True
    assert await _cursor(session_factory, "Bohr") == "msg-003"
    events = await _events(session_factory, "mark_read")
    assert [e["details"] for e in events] == [
        {"observed_from": "msg-001", "to": "msg-003", "via": "get_thread"}
    ]


async def test_rereading_writes_no_second_event(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _get(client, identity_name="Bohr")
    await _get(client, identity_name="Bohr")

    assert len(await _events(session_factory, "mark_read")) == 1


async def test_unregistered_or_missing_identity_makes_no_cursor_row(
    client: AsyncClient, session_factory: SF
) -> None:
    """warn period: the read goes through, no cursor row is created (msg-083)."""
    await _register(client, "Bohr")
    await _open(client)

    await _get(client, identity_name="bohr")  # exact match: not Bohr
    await _get(client, identity_name="Einstein")
    await _get(client)

    assert await _cursor_rows(session_factory) == 0
    assert await _events(session_factory, "mark_read") == []


async def test_before_the_first_sync_nobody_gets_a_cursor(
    client: AsyncClient, session_factory: SF
) -> None:
    await _open(client)
    await _get(client, identity_name="Bohr")
    assert await _cursor_rows(session_factory) == 0


async def test_summary_with_a_gap_does_not_advance(
    client: AsyncClient, session_factory: SF
) -> None:
    """A resolved thread's summary returns only the decide; the msgs between
    the cursor and it were not returned, so nothing is read (D-3)."""
    await _register(client, "Bohr")
    await _open(client)  # msg-001
    await _post(client)  # msg-002
    await _close(client)  # msg-003 decide

    view = await _get(client, identity_name="Bohr", mode="summary")
    assert [m["msg_id"] for m in view["messages"]] == ["msg-003"]

    assert await _cursor(session_factory, "Bohr") is None
    assert await _events(session_factory, "mark_read") == []


async def test_summary_right_after_the_cursor_reads_the_decide(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    r = await client.post(
        "/v1/projects/p/threads/T-1/read",
        json={"identity_name": "Bohr", "up_to_msg_id": "msg-002"},
    )
    assert r.status_code == 200, r.text
    await _close(client)  # msg-003

    await _get(client, identity_name="Bohr", mode="summary")

    assert await _cursor(session_factory, "Bohr") == "msg-003"


async def test_include_messages_false_returns_no_msgs_and_reads_nothing(
    client: AsyncClient, session_factory: SF
) -> None:
    """digest-only read (v1 §3): no msg body returned, no cursor moved."""
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)

    view = await _get(
        client, identity_name="Bohr", include_messages="false", include_digest="true"
    )

    assert view["messages"] == []
    assert view["digest"] is not None
    assert view["thread"]["msg_count"] == 2
    assert await _cursor_rows(session_factory) == 0


async def test_listing_unread_and_events_read_nothing(
    client: AsyncClient, session_factory: SF
) -> None:
    """Titles only: list_threads / unread / events move no cursor (D-3)."""
    await _register(client, "Bohr")
    await _open(client)

    for path, params in (
        ("/v1/projects/p/threads", {"identity_name": "Bohr"}),
        ("/v1/projects/p/unread", {"identity_name": "Bohr"}),
        ("/v1/projects/p/events", {"identity_name": "Bohr"}),
    ):
        r = await client.get(path, params=params)
        assert r.status_code == 200, (path, r.text)

    assert await _cursor_rows(session_factory) == 0


async def test_a_msg_posted_after_the_rows_were_read_stays_unread(
    client: AsyncClient, session_factory: SF
) -> None:
    """The target comes from the rows the response carried, never from the
    thread's latest at write time (Obj-1-4, msg-063): msg-003 lands between
    the read of msg-001..002 and the cursor write."""
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    await _post(client)  # msg-003, not in the "returned" rows below

    async with session_factory() as s:
        async with s.begin():
            advanced = await read_cursor_svc.advance_after_read(
                s,
                project="p",
                thread_id="T-1",
                identity="Bohr",
                returned_msg_ids=["msg-001", "msg-002"],
                complete=True,
            )
    assert advanced is True
    assert await _cursor(session_factory, "Bohr") == "msg-002"

    r = await client.get("/v1/projects/p/unread", params={"identity_name": "Bohr"})
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["unread_count"] == 1


# --- writes (D-3) ---------------------------------------------------------


async def test_open_and_post_advance_the_author(
    client: AsyncClient, session_factory: SF
) -> None:
    """The fix for "my own new thread counts as unread" (msg-061 背景)."""
    await _register(client, "Bohr")
    await _open(client, owner="Bohr")
    assert await _cursor(session_factory, "Bohr") == "msg-001"

    await _post(client, author="bob")
    await _post(client, author="Bohr")  # msg-003
    assert await _cursor(session_factory, "Bohr") == "msg-003"

    r = await client.get("/v1/projects/p/unread", params={"identity_name": "Bohr"})
    assert r.json()["items"] == []
    events = await _events(session_factory, "mark_read")
    assert [e["details"]["via"] for e in events] == ["post", "post"]
    assert [e["msg_id"] for e in events] == ["msg-001", "msg-003"]


async def test_close_advances_the_author(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "alice")
    await _open(client, owner="alice")
    await _post(client)
    await _close(client, author="alice")  # msg-003
    assert await _cursor(session_factory, "alice") == "msg-003"


async def test_post_by_an_unregistered_author_makes_no_cursor_row(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client, owner="alice")
    await _post(client, author="bob")
    assert await _cursor_rows(session_factory) == 0


async def test_post_advances_the_author_in_the_same_transaction(
    client: AsyncClient, session_factory: SF, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post that fails after the cursor write leaves neither the msg nor
    the cursor behind: the two commit or roll back together (v2 §5)."""
    await _register(client, "Bohr")
    await _open(client, owner="alice")

    real = read_cursor_svc.advance_after_post

    async def advance_then_fail(*args: Any, **kwargs: Any) -> bool:
        moved = await real(*args, **kwargs)
        assert moved is True
        raise ChatroomIntegrityError("injected after the cursor write")

    monkeypatch.setattr(read_cursor_svc, "advance_after_post", advance_then_fail)
    r = await client.post(
        "/v1/projects/p/threads/T-1/messages",
        json={"type": "report", "author": "Bohr", "content": "c"},
    )
    assert r.status_code == 409, r.text

    assert await _cursor_rows(session_factory) == 0
    async with session_factory() as s:
        msgs = await s.scalar(text("SELECT count(*) FROM messages WHERE project='p'"))
    assert msgs == 1


async def test_explicit_mark_read_event_says_explicit(
    client: AsyncClient, session_factory: SF
) -> None:
    await _open(client)
    r = await client.post(
        "/v1/projects/p/threads/T-1/read", json={"identity_name": "Bohr"}
    )
    assert r.status_code == 200, r.text
    events = await _events(session_factory, "mark_read")
    assert events[0]["details"]["via"] == "explicit"


# --- read-all (D-4) -------------------------------------------------------


async def _read_all(client: AsyncClient, identity: str) -> dict:
    r = await client.post("/v1/projects/p/read-all", json={"identity_name": identity})
    assert r.status_code == 200, r.text
    return r.json()


async def test_read_all_counts_seen_and_advanced_separately(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client, "T-1")
    await _post(client, "T-1")  # msg-002
    await _open(client, "T-2")  # msg-003
    await _close(client, "T-2")  # msg-004, resolved threads are included
    await _open(client, "T-3")  # msg-005
    r = await client.post(
        "/v1/projects/p/threads/T-3/read", json={"identity_name": "Bohr"}
    )
    assert r.json()["advanced"] is True  # already caught up on T-3

    body = await _read_all(client, "Bohr")

    assert body == {
        "project": "p",
        "identity_name": "Bohr",
        "threads_seen": 3,
        "advanced": 2,
        "skipped": None,
    }
    assert await _cursor(session_factory, "Bohr", "T-1") == "msg-002"
    assert await _cursor(session_factory, "Bohr", "T-2") == "msg-004"
    assert await _cursor(session_factory, "Bohr", "T-3") == "msg-005"
    bulk = await _events(session_factory, "mark_read_bulk")
    assert len(bulk) == 1
    assert bulk[0]["actor"] == "Bohr"
    assert bulk[0]["thread_id"] is None
    assert bulk[0]["details"] == {"advanced": 2, "threads_seen": 3}

    r = await client.get(
        "/v1/projects/p/unread",
        params={"identity_name": "Bohr", "include_resolved": "true"},
    )
    assert r.json()["items"] == []


async def test_read_all_rerun_advances_nothing_and_writes_no_event(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    first = await _read_all(client, "Bohr")
    second = await _read_all(client, "Bohr")

    assert first["advanced"] == 1
    assert second["advanced"] == 0
    assert second["threads_seen"] == 1
    assert len(await _events(session_factory, "mark_read_bulk")) == 1


async def test_read_all_never_moves_a_cursor_back(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    async with session_factory() as s:
        # A cursor ahead of a stale activity key: read-all must leave it.
        await s.execute(
            text(
                "INSERT INTO actor_read_cursors "
                "(project, identity_name, thread_id, last_read_msg_id, updated_at) "
                "VALUES ('p', 'Bohr', 'T-1', 'msg-002', now())"
            )
        )
        await s.execute(text("UPDATE threads SET last_msg_num = 1 WHERE thread_id = 'T-1'"))
        await s.commit()

    body = await _read_all(client, "Bohr")

    assert body["advanced"] == 0
    assert await _cursor(session_factory, "Bohr") == "msg-002"


async def test_read_all_for_an_unregistered_identity_writes_nothing(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)

    body = await _read_all(client, "bohr")

    assert body["skipped"] == "unknown"
    assert body["advanced"] == 0
    assert await _cursor_rows(session_factory) == 0
    assert await _events(session_factory, "mark_read_bulk") == []


async def test_read_all_requires_an_identity(client: AsyncClient) -> None:
    r = await client.post("/v1/projects/p/read-all", json={"identity_name": ""})
    assert r.status_code == 422, r.text


async def test_read_all_is_counted_as_an_identity_warning(client: AsyncClient) -> None:
    await _read_all(client, "Nobody")
    r = await client.get("/v1/identity-warnings", params={"route": "read_all"})
    items = r.json()["items"]
    assert [(i["reason"], i["identity"]) for i in items] == [("unknown", "Nobody")]


async def test_bulk_event_is_listed_by_the_events_api(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _read_all(client, "Bohr")
    r = await client.get("/v1/projects/p/events", params={"action": "mark_read_bulk"})
    assert r.status_code == 200, r.text
    assert [e["action"] for e in r.json()["items"]] == ["mark_read_bulk"]


async def test_msg_id_sql_matches_format_msg_id(session_factory: SF) -> None:
    async with session_factory() as s:
        for n in (1, 42, 999, 1000, 123456):
            got = await s.scalar(select(read_cursor_svc.msg_id_sql(literal(n))))
            assert got == format_msg_id(n)
