"""``read_advance=none`` on a post, and the ranged ``mark_read``.

T-conclair-read-advance-none-and-ranged-mark-read design v0.1 (msg-298),
go msg-299 (Einstein, advisories 1 and 3 taken into the tests here). The
use is Magickit's judgment page (msg-3094 Obj-6-5): post with
``read_advance=none``, then mark read exactly the range the page showed.

Only ``Bohr`` is registered, so only Bohr's cursor ever moves; ``alice``
(the owner) and ``bob`` post without touching any cursor.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

SF = async_sessionmaker[AsyncSession]


async def _register(client: AsyncClient, *names: str) -> None:
    r = await client.put("/v1/identities", json={"generation": 1, "names": list(names)})
    assert r.status_code == 200, r.text


async def _open(client: AsyncClient, thread_id: str = "T-1") -> None:
    r = await client.post(
        "/v1/projects/p/threads",
        json={"thread_id": thread_id, "title": "t", "owner": "alice", "propose_content": "x"},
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


async def _read(client: AsyncClient, thread_id: str = "T-1", **body: Any) -> tuple[int, dict]:
    r = await client.post(
        f"/v1/projects/p/threads/{thread_id}/read",
        json={"identity_name": "Bohr", **body},
    )
    return r.status_code, r.json()


async def _cursor(sf: SF, thread_id: str = "T-1") -> str | None:
    async with sf() as s:
        return await s.scalar(
            text(
                "SELECT last_read_msg_id FROM actor_read_cursors "
                "WHERE project='p' AND identity_name='Bohr' AND thread_id=:t"
            ),
            {"t": thread_id},
        )


async def _mark_read_events(sf: SF) -> int:
    async with sf() as s:
        return int(
            await s.scalar(
                text("SELECT count(*) FROM chatroom_events WHERE action='mark_read'")
            )
            or 0
        )


# --- A: read_advance on a post --------------------------------------------


async def test_post_with_none_leaves_the_author_cursor(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)  # msg-001
    await _post(client, author="Bohr", read_advance="none")  # msg-002

    assert await _cursor(session_factory) is None
    assert await _mark_read_events(session_factory) == 0


async def test_post_with_auto_advances_like_an_omitted_value(
    client: AsyncClient, session_factory: SF
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _post(client, author="Bohr", read_advance="auto")  # msg-002
    assert await _cursor(session_factory) == "msg-002"
    await _post(client, author="Bohr")  # msg-003, omitted
    assert await _cursor(session_factory) == "msg-003"
    assert await _mark_read_events(session_factory) == 2


async def test_unknown_read_advance_is_refused(client: AsyncClient) -> None:
    await _open(client)
    r = await client.post(
        "/v1/projects/p/threads/T-1/messages",
        json={"type": "report", "author": "bob", "content": "c", "read_advance": "later"},
    )
    assert r.status_code == 422, r.text


async def test_keyed_retry_with_other_read_advance_replays_and_keeps_first_effect(
    client: AsyncClient, session_factory: SF
) -> None:
    """The first accepted ``read_advance`` is final, in both directions."""
    await _register(client, "Bohr")
    await _open(client, "T-1")  # msg-001
    await _open(client, "T-2")  # msg-002

    # auto first, none on retry: stays advanced, no second event.
    first = await _post(client, "T-1", author="Bohr", idempotency_key="k", read_advance="auto")
    again = await _post(client, "T-1", author="Bohr", idempotency_key="k", read_advance="none")
    assert again["replayed"] is True
    assert again["msg"]["msg_id"] == first["msg"]["msg_id"] == "msg-003"
    assert await _cursor(session_factory, "T-1") == "msg-003"
    assert await _mark_read_events(session_factory) == 1

    # none first, auto on retry: stays unread, no event.
    first = await _post(client, "T-2", author="Bohr", idempotency_key="k", read_advance="none")
    again = await _post(client, "T-2", author="Bohr", idempotency_key="k", read_advance="auto")
    assert again["replayed"] is True
    assert again["msg"]["msg_id"] == first["msg"]["msg_id"] == "msg-004"
    assert await _cursor(session_factory, "T-2") is None
    assert await _mark_read_events(session_factory) == 1


# --- B: ranged mark_read ----------------------------------------------------


async def test_range_that_joins_the_cursor_advances(
    client: AsyncClient, session_factory: SF
) -> None:
    await _open(client)  # msg-001
    await _read(client, up_to_msg_id="msg-001")
    await _post(client)  # msg-002
    await _post(client)  # msg-003

    code, body = await _read(client, seen_from_msg_id="msg-002", up_to_msg_id="msg-003")
    assert code == 200, body
    assert body["advanced"] is True
    assert body["skipped"] is None
    assert body["last_read_msg_id"] == "msg-003"
    assert await _cursor(session_factory) == "msg-003"


async def test_unread_msg_before_the_range_is_a_gap(
    client: AsyncClient, session_factory: SF
) -> None:
    await _open(client)  # msg-001
    await _read(client, up_to_msg_id="msg-001")
    events_before = await _mark_read_events(session_factory)
    await _post(client)  # msg-002 (not shown)
    await _post(client)  # msg-003
    await _post(client)  # msg-004

    code, body = await _read(client, seen_from_msg_id="msg-003", up_to_msg_id="msg-004")
    assert code == 200, body
    assert body["advanced"] is False
    assert body["skipped"] == "gap"
    assert body["last_read_msg_id"] == "msg-001"
    assert await _cursor(session_factory) == "msg-001"
    assert await _mark_read_events(session_factory) == events_before


async def test_without_a_cursor_only_a_range_from_the_first_msg_advances(
    client: AsyncClient, session_factory: SF
) -> None:
    await _open(client)  # msg-001
    await _post(client)  # msg-002

    code, body = await _read(client, seen_from_msg_id="msg-002", up_to_msg_id="msg-002")
    assert code == 200, body
    assert body["skipped"] == "gap"
    assert body["last_read_msg_id"] is None
    assert body["updated_at"] is None
    assert await _cursor(session_factory) is None
    assert await _mark_read_events(session_factory) == 0

    code, body = await _read(client, seen_from_msg_id="msg-001", up_to_msg_id="msg-002")
    assert code == 200, body
    assert body["advanced"] is True
    assert await _cursor(session_factory) == "msg-002"


async def test_range_overlapping_the_read_part_advances_the_rest(
    client: AsyncClient, session_factory: SF
) -> None:
    """F <= C < U (advisory 3): part of the shown range was already read."""
    await _open(client)  # msg-001
    await _post(client)  # msg-002
    await _read(client, up_to_msg_id="msg-002")
    await _post(client)  # msg-003

    code, body = await _read(client, seen_from_msg_id="msg-001", up_to_msg_id="msg-003")
    assert code == 200, body
    assert body["advanced"] is True
    assert await _cursor(session_factory) == "msg-003"


async def test_range_already_read_is_a_plain_no_op(
    client: AsyncClient, session_factory: SF
) -> None:
    """C >= U (advisory 3): ``advanced=False`` with ``skipped`` unset."""
    await _open(client)  # msg-001
    await _post(client)  # msg-002
    await _post(client)  # msg-003
    await _read(client, up_to_msg_id="msg-003")
    events_before = await _mark_read_events(session_factory)

    code, body = await _read(client, seen_from_msg_id="msg-002", up_to_msg_id="msg-003")
    assert code == 200, body
    assert body["advanced"] is False
    assert body["skipped"] is None
    assert body["last_read_msg_id"] == "msg-003"
    assert await _mark_read_events(session_factory) == events_before


async def test_other_threads_msgs_between_cursor_and_range_are_no_gap(
    client: AsyncClient, session_factory: SF
) -> None:
    """Advisory 3: msg ids are project-wide, so a jump is not an unread msg."""
    await _open(client, "T-1")  # msg-001
    await _read(client, "T-1", up_to_msg_id="msg-001")
    await _open(client, "T-2")  # msg-002
    await _post(client, "T-2")  # msg-003
    await _post(client, "T-1")  # msg-004

    code, body = await _read(client, "T-1", seen_from_msg_id="msg-004", up_to_msg_id="msg-004")
    assert code == 200, body
    assert body["advanced"] is True
    assert await _cursor(session_factory, "T-1") == "msg-004"


async def test_range_requests_that_are_refused(client: AsyncClient) -> None:
    await _open(client, "T-1")  # msg-001
    await _post(client, "T-1")  # msg-002
    await _open(client, "T-2")  # msg-003

    cases: list[dict[str, Any]] = [
        {"seen_from_msg_id": "msg-002", "up_to_msg_id": "msg-001"},  # F > U
        {"seen_from_msg_id": "msg-003", "up_to_msg_id": "msg-002"},  # F elsewhere
        {"seen_from_msg_id": "msg-001", "up_to_msg_id": ""},  # no explicit end
        {"seen_from_msg_id": "msg-001"},  # no end at all
    ]
    for case in cases:
        code, body = await _read(client, "T-1", **case)
        assert code == 409, (case, body)
        assert body["error_type"] == "ChatroomIntegrityError", (case, body)


async def test_blank_range_start_is_refused_and_writes_nothing(
    client: AsyncClient, session_factory: SF
) -> None:
    """PR #55 gate round 1: a blank start must not fall back to the unranged
    path (which would mark read the unread msg-002)."""
    await _open(client)  # msg-001
    await _read(client, up_to_msg_id="msg-001")
    await _post(client)  # msg-002, unread
    await _post(client)  # msg-003
    events_before = await _mark_read_events(session_factory)

    cases: list[dict[str, Any]] = [
        {"seen_from_msg_id": ""},
        {"seen_from_msg_id": "   "},
        {"seen_from_msg_id": "", "up_to_msg_id": "msg-003"},
        {"seen_from_msg_id": "   ", "up_to_msg_id": "msg-003"},
    ]
    for case in cases:
        code, body = await _read(client, **case)
        assert code == 409, (case, body)
        assert body["error_type"] == "ChatroomIntegrityError", (case, body)
    assert await _cursor(session_factory) == "msg-001"
    assert await _mark_read_events(session_factory) == events_before


# --- A + B: the judgment-page sequence -----------------------------------


async def test_post_none_then_ranged_read_leaves_later_msgs_unread(
    client: AsyncClient, session_factory: SF
) -> None:
    """D-3 (msg-2475): read up to the msg shown when the ruling was sent."""
    await _register(client, "Bohr")
    await _open(client)  # msg-001
    await _post(client)  # msg-002; the page shows msg-001..msg-002
    await _post(client)  # msg-003 arrives after the page was rendered
    await _post(client, author="Bohr", read_advance="none")  # msg-004, the ruling

    code, body = await _read(client, seen_from_msg_id="msg-001", up_to_msg_id="msg-002")
    assert code == 200, body
    assert body["advanced"] is True
    assert await _cursor(session_factory) == "msg-002"

    r = await client.get("/v1/projects/p/unread", params={"identity_name": "Bohr"})
    assert r.status_code == 200, r.text
    items = {i["thread_id"]: i for i in r.json()["items"]}
    assert items["T-1"]["unread_count"] == 2  # msg-003 and the ruling itself
