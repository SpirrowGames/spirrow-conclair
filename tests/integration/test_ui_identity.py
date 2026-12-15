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
from httpx import AsyncClient, Response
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
    read: bool
    #: Sends one request carrying ``identity`` (None = missing): reads through
    #: the cookie, writes through the form's owner / author.
    send: Callable[[AsyncClient, str | None], Awaitable[int]]


async def _get(
    client: AsyncClient, path: str, identity: str | None, **params: str
) -> int:
    return (await _get_r(client, path, identity, **params)).status_code


async def _get_r(
    client: AsyncClient, path: str, identity: str | None, **params: str
) -> Response:
    cookies = {COOKIE: identity} if identity is not None else None
    client.cookies.clear()
    return await client.get(path, cookies=cookies, params=params or None)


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
    Entry("threads_page", "ui:list_threads", True,
          _reader(f"/ui/projects/{P}/threads")),
    Entry("threads_fragment", "ui:list_threads", True,
          _reader(f"/ui/projects/{P}/threads/_rows")),
    Entry("thread_detail_page", "ui:get_thread", True,
          _reader(f"/ui/projects/{P}/threads/T-1")),
    Entry("thread_messages_fragment", "ui:get_thread", True,
          _reader(f"/ui/projects/{P}/threads/T-1/_messages")),
    Entry("events_page", "ui:events", True,
          _reader(f"/ui/projects/{P}/events")),
    Entry("events_fragment", "ui:events", True,
          _reader(f"/ui/projects/{P}/events/_rows")),
    Entry("threads_open", "ui:open_thread", False, _send_open),
    Entry("messages_post", "ui:post_message", False, _send_post),
    Entry("threads_close", "ui:close_thread", False, _send_close),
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
    one, and no other route -- the same-named API route included -- moves
    at all. Reads with a missing / unknown identity make no cursor row."""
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
    if expected_reason:
        ((reason, ident),) = expected_reason.items()
        assert ui_delta == 1
        key = (entry.ui_route, reason, ident)
        assert after.get(key, 0) - before.get(key, 0) == 1
    else:
        assert ui_delta == 0
    # Nothing but this entry's own ui: route moved (this is what pins the
    # API route's +0: msg-125, PR #47 gate round 1 Obj-1-5).
    changed = {k for k in after if after[k] != before.get(k, 0)}
    assert all(k[0] == entry.ui_route for k in changed), changed

    if entry.read and case != "registered":
        assert await _cursor_rows(session_factory) == rows_before


async def test_missing_write_identity_is_counted_then_refused_as_a_flash(
    client: AsyncClient, session_factory: SF
) -> None:
    """A UI write without owner / author reaches the count and is then
    refused by the request schema as a ValidationError flash, not a 422 --
    and refused means nothing was written: no thread opened, no msg posted,
    the thread not closed (PR #47 gate round 1 Obj-1-3)."""
    await _open(client)
    r_open = await client.post(
        f"/ui/projects/{P}/threads",
        data={"thread_id": "T-NEW", "title": "t", "propose_content": "x"},
    )
    r_post = await client.post(
        f"/ui/projects/{P}/threads/T-1/messages", data={"type": "report", "content": "c"}
    )
    r_close = await client.post(
        f"/ui/projects/{P}/threads/T-1/close", data={"summary_content": "done"}
    )
    for r in (r_open, r_post, r_close):
        assert r.status_code == 200, r.text
        assert "ValidationError" in r.text
        assert "hx-redirect" not in r.headers
        assert "hx-trigger" not in r.headers
        assert "hx-refresh" not in r.headers

    counts = await _counts(session_factory)
    assert counts[("ui:open_thread", "missing", "")] == 1
    assert counts[("ui:post_message", "missing", "")] == 1
    assert counts[("ui:close_thread", "missing", "")] == 1

    assert (await client.get(f"/v1/projects/{P}/threads/T-NEW")).status_code == 404
    thread = (await client.get(f"/v1/projects/{P}/threads/T-1")).json()
    assert thread["thread"]["status"] != "resolved"
    assert [m["msg_id"] for m in thread["messages"]] == ["msg-001"]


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
    # The poll sends the viewer its page was rendered for (hx-vals
    # shown_viewer); the page itself reads as the cookie.
    shown = {"shown_viewer": "Bohr"} if path.endswith("/_messages") else {}

    assert await _get(client, path, "Bohr", **shown) == 200
    assert await _cursor(session_factory, "Bohr") == "msg-003"

    await _post(client)
    assert await _get(client, path, "Bohr", **shown) == 200
    assert await _cursor(session_factory, "Bohr") == "msg-004"


# --- a browser-wide cookie vs the viewer a page was drawn for ------------
#
# PR #47 gate rounds 1-3. The viewer changes by a form post + redirect, and
# a page drawn for another viewer is neither patched nor reloaded by itself:
# its poll moves no cursor and shows a reload banner, so an unsent post in
# the form survives. The server contract below is all the browser has to
# follow: a fixed shown_viewer in the poll, a banner (never HX-Refresh) on a
# mismatch, a 303 on a change. No asynchronous response redraws the widget.

POLL = f"/ui/projects/{P}/threads/T-1/_messages"


async def test_detail_page_renders_the_viewer_it_read_as_and_fixes_it_in_the_poll(
    client: AsyncClient,
) -> None:
    await _register(client, "Bohr", "Heisenberg")
    await _open(client)
    r = await _get_r(client, f"/ui/projects/{P}/threads/T-1", "Bohr")
    assert r.status_code == 200, r.text
    assert 'hx-get="/ui/viewer/_widget"' not in r.text
    assert "hx-vals='{\"shown_viewer\": \"Bohr\"}'" in r.text
    assert "hx-include" not in r.text
    # Round 5: this page holds a draft (the post form), so the viewer is
    # shown read-only and switched on its own page -- no viewer form, no
    # select and no switch script here.
    assert '<strong class="viewer-active">Bohr</strong>' in r.text
    assert (
        'href="/ui/viewer?next=/ui/projects/p/threads/T-1" target="_blank" rel="noopener">変更</a>'
    ) in r.text
    assert 'action="/ui/viewer"' not in r.text
    assert 'id="viewer-select"' not in r.text
    assert "onsubmit" not in r.text
    assert "<textarea" in r.text  # the draft this protects
    # Round 6: the switch page opens in a new tab (asserted on the link
    # above), so this tab -- and its draft -- is never navigated away from.


async def test_detail_page_with_unregistered_cookie_is_drawn_for_nobody(
    client: AsyncClient,
) -> None:
    await _register(client, "Bohr")
    await _open(client)
    r = await _get_r(client, f"/ui/projects/{P}/threads/T-1", "Ghost")
    assert r.status_code == 200, r.text
    assert "hx-vals='{\"shown_viewer\": \"\"}'" in r.text
    assert '<strong class="viewer-active">（未選択）</strong>' in r.text


@pytest.mark.parametrize(
    ("cookie", "shown"),
    [("Heisenberg", "Bohr"), (None, "Bohr"), ("Bohr", "")],
    ids=["switched_elsewhere", "cleared_elsewhere", "set_elsewhere"],
)
async def test_poll_moves_no_cursor_and_prompts_when_the_page_was_drawn_for_another_viewer(
    client: AsyncClient, session_factory: SF, cookie: str | None, shown: str
) -> None:
    """Another tab changed the browser-wide cookie: this page's poll moves
    nobody's cursor and shows a reload banner. It does not reload the page
    by itself (no HX-Refresh), so an unsent post is not thrown away."""
    await _register(client, "Bohr", "Heisenberg")
    await _open(client)
    await _post(client)

    r = await _get_r(client, POLL, cookie, shown_viewer=shown)
    assert r.status_code == 200, r.text
    assert "hx-refresh" not in r.headers
    assert "hx-redirect" not in r.headers
    assert "viewer-stale" in r.text
    assert '<a href="/ui/projects/p/threads/T-1?mode=full">再読み込み</a>' in r.text
    # The messages are still returned to the page.
    assert "msg-002" in r.text
    assert await _cursor_rows(session_factory) == 0


async def test_reloaded_page_then_polls_as_the_new_viewer(
    client: AsyncClient, session_factory: SF
) -> None:
    """After the reload the page is drawn for Heisenberg; its poll matches
    the cookie, moves Heisenberg's cursor and does not reload again."""
    await _register(client, "Bohr", "Heisenberg")
    await _open(client)
    await _post(client)

    page = await _get_r(client, f"/ui/projects/{P}/threads/T-1", "Heisenberg")
    assert "hx-vals='{\"shown_viewer\": \"Heisenberg\"}'" in page.text
    await _post(client)
    r = await _get_r(client, POLL, "Heisenberg", shown_viewer="Heisenberg")
    assert r.status_code == 200, r.text
    assert "hx-refresh" not in r.headers
    assert "viewer-stale" not in r.text
    assert await _cursor(session_factory, "Heisenberg") == "msg-003"
    assert await _cursor(session_factory, "Bohr") is None


async def test_poll_with_an_unregistered_cookie_on_a_page_for_nobody_does_not_reload(
    client: AsyncClient, session_factory: SF
) -> None:
    """No reload loop: a cookie that resolves to nobody matches a page drawn
    for nobody."""
    await _register(client, "Bohr")
    await _open(client)
    r = await _get_r(client, POLL, "Ghost", shown_viewer="")
    assert r.status_code == 200, r.text
    assert "hx-refresh" not in r.headers
    assert "viewer-stale" not in r.text
    assert await _cursor_rows(session_factory) == 0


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


async def test_widget_shows_active_viewer_and_links_to_switch_page(
    client: AsyncClient,
) -> None:
    await _register(client, "Heisenberg", "Bohr")
    client.cookies.clear()
    r = await client.get(
        "/ui/viewer/_widget",
        cookies={COOKIE: "Bohr"},
        headers={"HX-Current-URL": "http://localhost/ui/projects/p/events?limit=5"},
    )
    assert r.status_code == 200, r.text
    assert "閲覧者（既読用）" in r.text
    assert '<strong class="viewer-active">Bohr</strong>' in r.text
    assert (
        'href="/ui/viewer?next=/ui/projects/p/events%3Flimit%3D5"'
        ' target="_blank" rel="noopener">変更</a>'
    ) in r.text
    # Read-only: the navbar carries no switch form (round 5).
    assert "<select" not in r.text
    assert "<form" not in r.text
    assert "未同期" not in r.text


async def test_viewer_page_switches_from_a_page_without_drafts(client: AsyncClient) -> None:
    """The switch page lists the registry, marks the cookie, posts to
    /ui/viewer with the page to return to, and holds no draft or script."""
    await _register(client, "Heisenberg", "Bohr")
    client.cookies.clear()
    r = await client.get(
        "/ui/viewer",
        params={"next": "/ui/projects/p/events?limit=5"},
        cookies={COOKIE: "Bohr"},
    )
    assert r.status_code == 200, r.text
    assert '<option value="Bohr" selected>' in r.text
    assert '<option value="Heisenberg" >' in r.text
    assert 'method="post" action="/ui/viewer"' in r.text
    assert 'name="next" value="/ui/projects/p/events?limit=5"' in r.text
    assert '<button type="submit" class="btn btn-sm">切替</button>' in r.text
    assert '<a href="/ui/projects/p/events?limit=5">元のページに戻る</a>' in r.text
    assert "<textarea" not in r.text
    assert "onsubmit" not in r.text
    assert "onchange" not in r.text


@pytest.mark.parametrize("next_value", ["https://evil.example/ui/x", "/ui/../v1/projects", "http://[invalid"])
async def test_viewer_page_returns_only_to_a_ui_path(
    client: AsyncClient, next_value: str
) -> None:
    await _register(client, "Bohr")
    r = await client.get("/ui/viewer", params={"next": next_value})
    assert r.status_code == 200, r.text
    assert 'name="next" value="/ui/"' in r.text
    assert '<a href="/ui/">元のページに戻る</a>' in r.text


async def test_viewer_page_shows_unsynced_while_registry_is_empty(client: AsyncClient) -> None:
    r = await client.get("/ui/viewer")
    assert r.status_code == 200, r.text
    assert "未同期" in r.text
    assert "<select" not in r.text


async def test_set_viewer_sets_the_cookie_and_returns_to_the_page(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    r = await client.post(
        "/ui/viewer", data={"identity_name": "Bohr", "next": "/ui/projects/p/threads/T-1"}
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/ui/projects/p/threads/T-1"
    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith(f"{COOKIE}=Bohr;")
    lowered = set_cookie.lower()
    assert "path=/" in lowered
    assert "httponly" in lowered
    assert "samesite=lax" in lowered


@pytest.mark.parametrize(
    "next_value",
    [
        "https://evil.example/ui/x",
        "//evil.example/ui/x",
        "/v1/projects",
        "",
        "javascript:x",
        # Round 3: prefixes that a browser resolves outside /ui/.
        "/ui/../v1/projects",
        "/ui/./../v1/projects",
        "/ui/%2e%2e/v1/projects",
        "/ui/%2E%2E/v1/projects",
        "/ui/.%2e/v1/projects",
        "/ui/%252e%252e/v1/projects",
        "/ui/..\\v1/projects",
        "/ui/%5c../v1/projects",
        # Round 3: values urlsplit cannot parse.
        "http://[invalid",
        "//[invalid/ui/x",
    ],
)
async def test_set_viewer_returns_only_to_a_ui_path(
    client: AsyncClient, next_value: str
) -> None:
    """Both destinations derived from ``next`` -- the 303 and the refusal
    page's back link -- are ``/ui/`` when ``next`` is not a plain /ui/ path."""
    await _register(client, "Bohr")
    r = await client.post("/ui/viewer", data={"identity_name": "Bohr", "next": next_value})
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/ui/"
    refused = await client.post("/ui/viewer", data={"identity_name": "Ghost", "next": next_value})
    assert refused.status_code == 422, refused.text
    assert '<a href="/ui/">元のページに戻る</a>' in refused.text
    assert 'name="next" value="/ui/"' in refused.text


@pytest.mark.parametrize(
    "current_url",
    ["http://[invalid", "http://localhost/ui/../v1/projects", "http://localhost/ui/%2e%2e/v1"],
)
async def test_malformed_return_url_falls_back_to_ui(
    client: AsyncClient, current_url: str
) -> None:
    """HX-Current-URL that cannot be parsed, or that resolves outside /ui/,
    gives the widget's switch link a ``next`` of ``/ui/`` instead of an error."""
    await _register(client, "Bohr")
    r = await client.get("/ui/viewer/_widget", headers={"HX-Current-URL": current_url})
    assert r.status_code == 200, r.text
    assert (
        'href="/ui/viewer?next=/ui/" target="_blank" rel="noopener">変更</a>'
    ) in r.text


async def test_set_viewer_refuses_unregistered_name(client: AsyncClient) -> None:
    """Refused with a page saying so; the cookie is untouched and nothing
    redirects, so the browser does not go on as if it had changed."""
    await _register(client, "Bohr")
    client.cookies.clear()
    r = await client.post(
        "/ui/viewer",
        data={"identity_name": "Ghost", "next": "/ui/projects/p/threads/T-1"},
        cookies={COOKIE: "Bohr"},
    )
    assert r.status_code == 422, r.text
    assert "set-cookie" not in r.headers
    assert "location" not in r.headers
    assert "<strong>'Ghost'</strong> は registry にありません" in r.text
    assert '<a href="/ui/projects/p/threads/T-1">' in r.text
    # The page's own widget shows the viewer still in force.
    assert '<option value="Bohr" selected>' in r.text


async def test_set_viewer_refuses_any_name_before_first_sync(client: AsyncClient) -> None:
    r = await client.post("/ui/viewer", data={"identity_name": "Bohr"})
    assert r.status_code == 422, r.text
    assert "set-cookie" not in r.headers


async def test_set_viewer_empty_clears_the_cookie(client: AsyncClient) -> None:
    await _register(client, "Bohr")
    r = await client.post("/ui/viewer", data={"identity_name": "", "next": "/ui/"})
    assert r.status_code == 303, r.text
    set_cookie = r.headers["set-cookie"].lower()
    assert set_cookie.startswith(f"{COOKIE}=")
    assert "max-age=0" in set_cookie
