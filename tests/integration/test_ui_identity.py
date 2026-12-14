"""Web UI identity: the viewer cookie, ui: warning counts, UI auto-read (PR3).

T-identity-required-and-auto-read-cursor: ruling msg-061 D-2 / D-3 / D-5,
design v2 §2; PR3 scope v3 (msg-125) after Obj-5-1..5-3 (msg-123) and
Obj-6-1 (msg-124 / msg-125).

The registry copy starts empty in every test (conftest resets it). ``Bohr``
is registered in each test that needs a registered name; ``Ghost`` never is.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

SF = async_sessionmaker[AsyncSession]
P = "p"
COOKIE = "conclair_identity"


async def _register(client: AsyncClient, *names: str) -> None:
    r = await client.put("/v1/identities", json={"generation": 1, "names": list(names)})
    assert r.status_code == 200, r.text


async def _open(client: AsyncClient, thread_id: str = "T-1", owner: str = "alice") -> None:
    r = await client.post(
        f"/v1/projects/{P}/threads",
        json={"thread_id": thread_id, "title": "t", "owner": owner, "propose_content": "x"},
    )
    assert r.status_code == 201, r.text


async def _post(client: AsyncClient, thread_id: str = "T-1", author: str = "bob") -> None:
    r = await client.post(
        f"/v1/projects/{P}/threads/{thread_id}/messages",
        json={"type": "report", "author": author, "content": "c"},
    )
    assert r.status_code == 201, r.text


async def _counts(sf: SF) -> dict[tuple[str, str, str], int]:
    async with sf() as s:
        rows = (
            await s.execute(text("SELECT route, reason, identity, count FROM identity_warnings"))
        ).all()
    return {(r[0], r[1], r[2]): int(r[3]) for r in rows}


def _route_total(counts: dict[tuple[str, str, str], int], route: str) -> int:
    return sum(n for (r, _, _), n in counts.items() if r == route)


async def _cursor(sf: SF, identity: str, thread_id: str = "T-1") -> str | None:
    async with sf() as s:
        return await s.scalar(
            text(
                "SELECT last_read_msg_id FROM actor_read_cursors "
                "WHERE project=:p AND identity_name=:i AND thread_id=:t"
            ),
            {"p": P, "i": identity, "t": thread_id},
        )


async def _cursor_rows(sf: SF) -> int:
    async with sf() as s:
        return int(await s.scalar(text("SELECT count(*) FROM actor_read_cursors")) or 0)


# --- the nine UI entries (msg-125 table) ----------------------------------


@dataclass(frozen=True)
class Entry:
    name: str
    ui_route: str
    api_route: str
    read: bool
    #: Sends one request carrying ``identity`` (None = missing): reads through
    #: the cookie, writes through the form's owner / author.
    send: Callable[[AsyncClient, str | None], Awaitable[int]]


async def _get(client: AsyncClient, path: str, identity: str | None) -> int:
    cookies = {COOKIE: identity} if identity is not None else None
    client.cookies.clear()
    r = await client.get(path, cookies=cookies)
    return r.status_code


def _reader(path: str) -> Callable[[AsyncClient, str | None], Awaitable[int]]:
    async def send(client: AsyncClient, identity: str | None) -> int:
        return await _get(client, path, identity)

    return send


async def _send_open(client: AsyncClient, identity: str | None) -> int:
    data = {"thread_id": "T-NEW", "title": "t", "propose_content": "x"}
    if identity is not None:
        data["owner"] = identity
    r = await client.post(f"/ui/projects/{P}/threads", data=data)
    return r.status_code


async def _send_post(client: AsyncClient, identity: str | None) -> int:
    data = {"type": "report", "content": "c"}
    if identity is not None:
        data["author"] = identity
    r = await client.post(f"/ui/projects/{P}/threads/T-1/messages", data=data)
    return r.status_code


async def _send_close(client: AsyncClient, identity: str | None) -> int:
    data = {"summary_content": "done"}
    if identity is not None:
        data["author"] = identity
    r = await client.post(f"/ui/projects/{P}/threads/T-1/close", data=data)
    return r.status_code


ENTRIES = [
    Entry("threads_page", "ui:list_threads", "list_threads", True,
          _reader(f"/ui/projects/{P}/threads")),
    Entry("threads_fragment", "ui:list_threads", "list_threads", True,
          _reader(f"/ui/projects/{P}/threads/_rows")),
    Entry("thread_detail_page", "ui:get_thread", "get_thread", True,
          _reader(f"/ui/projects/{P}/threads/T-1")),
    Entry("thread_messages_fragment", "ui:get_thread", "get_thread", True,
          _reader(f"/ui/projects/{P}/threads/T-1/_messages")),
    Entry("events_page", "ui:events", "events", True,
          _reader(f"/ui/projects/{P}/events")),
    Entry("events_fragment", "ui:events", "events", True,
          _reader(f"/ui/projects/{P}/events/_rows")),
    Entry("threads_open", "ui:open_thread", "open_thread", False, _send_open),
    Entry("messages_post", "ui:post_message", "post_message", False, _send_post),
    Entry("threads_close", "ui:close_thread", "close_thread", False, _send_close),
]

CASES = {
    "missing": (None, {"missing": ""}),
    "unknown": ("Ghost", {"unknown": "Ghost"}),
    "registered": ("Bohr", {}),
}


@pytest.mark.parametrize("case", list(CASES))
@pytest.mark.parametrize("entry", ENTRIES, ids=[e.name for e in ENTRIES])
async def test_each_ui_entry_counts_once_under_its_ui_route(
    client: AsyncClient, session_factory: SF, entry: Entry, case: str
) -> None:
    """Obj-6-1 fix_min: per entry, one UI request moves ``ui:<route>`` by
    exactly 1 for a missing / unknown identity and by 0 for a registered
    one, and the same-named API route by 0 in every case. Reads with a
    missing / unknown identity make no cursor row."""
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    before = await _counts(session_factory)
    rows_before = await _cursor_rows(session_factory)

    identity, expected_reason = CASES[case]
    status = await entry.send(client, identity)
    assert status == 200, (entry.name, case, status)

    after = await _counts(session_factory)
    ui_delta = _route_total(after, entry.ui_route) - _route_total(before, entry.ui_route)
    api_delta = _route_total(after, entry.api_route) - _route_total(before, entry.api_route)
    assert api_delta == 0
    if expected_reason:
        ((reason, ident),) = expected_reason.items()
        assert ui_delta == 1
        key = (entry.ui_route, reason, ident)
        assert after.get(key, 0) - before.get(key, 0) == 1
    else:
        assert ui_delta == 0
    # Nothing but this entry's own ui: route moved.
    changed = {k for k in after if after[k] != before.get(k, 0)}
    assert all(k[0] == entry.ui_route for k in changed), changed

    if entry.read and case != "registered":
        assert await _cursor_rows(session_factory) == rows_before


async def test_missing_write_identity_is_counted_then_refused_as_a_flash(
    client: AsyncClient, session_factory: SF
) -> None:
    """A UI write without owner / author reaches the count and is then
    refused by the request schema as a ValidationError flash, not a 422."""
    await _open(client)
    for send in (_send_open, _send_post, _send_close):
        r_status = await send(client, None)
        assert r_status == 200
    r = await client.post(
        f"/ui/projects/{P}/threads/T-1/messages", data={"type": "report", "content": "c"}
    )
    assert "ValidationError" in r.text
    counts = await _counts(session_factory)
    assert counts[("ui:open_thread", "missing", "")] == 1
    assert counts[("ui:post_message", "missing", "")] == 2
    assert counts[("ui:close_thread", "missing", "")] == 1


# --- UI reads move the cursor over what they returned (D-3) ---------------


@pytest.mark.parametrize(
    "path", [f"/ui/projects/{P}/threads/T-1", f"/ui/projects/{P}/threads/T-1/_messages"],
    ids=["thread_detail_page", "thread_messages_fragment"],
)
async def test_registered_viewer_read_advances_to_the_last_returned_msg(
    client: AsyncClient, session_factory: SF, path: str
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    await _post(client)
    await _post(client)

    assert await _get(client, path, "Bohr") == 200
    assert await _cursor(session_factory, "Bohr") == "msg-003"

    await _post(client)
    assert await _get(client, path, "Bohr") == 200
    assert await _cursor(session_factory, "Bohr") == "msg-004"


@pytest.mark.parametrize(
    "path", [f"/ui/projects/{P}/threads", f"/ui/projects/{P}/threads/_rows",
             f"/ui/projects/{P}/events", f"/ui/projects/{P}/events/_rows"],
)
async def test_title_and_event_reads_move_no_cursor(
    client: AsyncClient, session_factory: SF, path: str
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    assert await _get(client, path, "Bohr") == 200
    assert await _cursor_rows(session_factory) == 0


# --- the viewer widget / cookie -------------------------------------------


async def test_widget_shows_unsynced_and_no_select_while_registry_is_empty(
    client: AsyncClient,
) -> None:
    r = await client.get("/ui/viewer/_widget")
    assert r.status_code == 200, r.text
    assert "未同期" in r.text
    assert "<select" not in r.text


async def test_widget_lists_registry_names_and_marks_the_cookie(client: AsyncClient) -> None:
    await _register(client, "Heisenberg", "Bohr")
    client.cookies.clear()
    r = await client.get("/ui/viewer/_widget", cookies={COOKIE: "Bohr"})
    assert r.status_code == 200, r.text
    assert "閲覧者（既読用）" in r.text
    assert '<option value="Bohr" selected>' in r.text
    assert '<option value="Heisenberg" >' in r.text
    assert "未同期" not in r.text


async def test_set_viewer_sets_the_cookie_for_a_registered_name(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    r = await client.post("/ui/viewer", data={"identity_name": "Bohr"})
    assert r.status_code == 200, r.text
    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith(f"{COOKIE}=Bohr;")
    lowered = set_cookie.lower()
    assert "path=/" in lowered
    assert "httponly" in lowered
    assert "samesite=lax" in lowered


async def test_set_viewer_refuses_unregistered_name(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    r = await client.post("/ui/viewer", data={"identity_name": "Ghost"})
    assert r.status_code == 422, r.text
    assert "set-cookie" not in r.headers
    assert "Ghost" in r.text


async def test_set_viewer_refuses_any_name_before_first_sync(client: AsyncClient) -> None:
    r = await client.post("/ui/viewer", data={"identity_name": "Bohr"})
    assert r.status_code == 422, r.text
    assert "set-cookie" not in r.headers


async def test_set_viewer_empty_clears_the_cookie(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    r = await client.post("/ui/viewer", data={"identity_name": ""})
    assert r.status_code == 200, r.text
    set_cookie = r.headers["set-cookie"].lower()
    assert set_cookie.startswith(f"{COOKIE}=")
    assert "max-age=0" in set_cookie
