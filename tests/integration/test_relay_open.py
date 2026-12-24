"""Stage-1 relay-open route on the UDS principal app.

spirrow-magickit/T-chatroom-relay-open-thread v1 §1 / §4 as revised by v2
(msg-2309); Conclair half on spirrow-conclair/T-conclair-relay-open-thread.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

PROJECT = "relay-open-proj"
RELAY = "tailnet:magickit-relay"


def _app(**update: Any):  # type: ignore[no-untyped-def]
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    settings = get_settings().model_copy(update={"relay_principal": RELAY, **update})
    return create_principal_app(settings)


@pytest.fixture
async def uds(client: AsyncClient) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://p") as c:
        yield c


async def _origin(
    client: AsyncClient, thread_id: str = "T-O", *, nxt: str = "Bohr", project: str = PROJECT
) -> str:
    resp = await client.post(
        f"/v1/projects/{project}/threads",
        json={"thread_id": thread_id, "title": "o", "owner": "Fermi", "propose_content": "p"},
    )
    assert resp.status_code == 201, resp.text
    resp = await client.post(
        f"/v1/projects/{project}/threads/{thread_id}/messages",
        json={"type": "answer", "author": "Einstein", "content": "go", "next_participant": nxt},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["msg"]["msg_id"]  # type: ignore[no-any-return]


def _body(head: str, **over: Any) -> dict[str, Any]:
    body = {
        "head_msg_id": head,
        "persona": "Bohr",
        "project": PROJECT,
        "thread_id": "T-NEW",
        "title": "new thread",
        "content": "the proposal\nNEXT: Einstein",
        "authenticated_principal": RELAY,
    }
    body.update(over)
    return body


async def _open(  # type: ignore[no-untyped-def]
    uds: AsyncClient, head: str, *, origin: str = "T-O", path_project: str = PROJECT, **over: Any
):
    # Serialised by hand with ASCII escapes so a lone surrogate can be sent.
    return await uds.post(
        f"/v1/projects/{path_project}/threads/{origin}/relay-open",
        content=json.dumps(_body(head, **over)),
        headers={"content-type": "application/json"},
    )


def _refused(resp, status: int, code: str) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == status, resp.text
    assert resp.json()["error_type"] == code, resp.text


@pytest.mark.asyncio
async def test_open_writes_thread_msg001_and_origin_report(
    client: AsyncClient, uds: AsyncClient
) -> None:
    head = await _origin(client)
    resp = await _open(uds, head)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    view = (await client.get(f"/v1/projects/{PROJECT}/threads/T-NEW")).json()
    assert view["thread"]["owner"] == "Bohr"
    assert view["thread"]["tags"] == ["relay-opened"]
    [first] = view["messages"]
    assert first["author"] == "Bohr"
    assert first["role"] == "proposer"
    assert first["references_threads"] == ["T-O"]
    assert first["content"] == (
        f"<!-- mindwire:relay-open v1 origin={PROJECT}/T-O head={head} persona=Bohr -->\n"
        "the proposal\nNEXT: Einstein"
    )
    origin = (await client.get(f"/v1/projects/{PROJECT}/threads/T-O")).json()
    report = origin["messages"][-1]
    assert report["msg_id"] == out["report_msg_id"]
    assert report["content"] == "起票: T-NEW"
    assert out["relay_origin"] == {
        "kind": "open",
        "project": PROJECT,
        "thread_id": "T-O",
        "head_msg_id": head,
        "persona": "Bohr",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "status", "code"),
    [
        ({"project": "elsewhere"}, 403, "RelayOpenCrossProject"),
        ({"persona": "bohr"}, 403, "RelayRoleNotAllowed"),
        ({"persona": "Einstein"}, 403, "RelayRoleNotAllowed"),
        ({"authenticated_principal": "google:a@example.com"}, 403, "RelayPrincipalNotAllowed"),
        ({"title": "a\nb"}, 422, "RelayIdentifierNotRepresentable"),
        ({"title": "x mindwire:relay"}, 422, "RelayMarkerInBody"),
        ({"content": "<!-- mindwire:relay-open v1 -->\nx"}, 422, "RelayMarkerInBody"),
        ({"content": "x\nnext: fermi"}, 422, "ForbiddenHandoff"),
        ({"thread_id": "T-x\n"}, 422, "RelayIdentifierNotRepresentable"),
    ],
)
async def test_request_level_refusals(
    client: AsyncClient, uds: AsyncClient, over: dict[str, Any], status: int, code: str
) -> None:
    head = await _origin(client)
    _refused(await _open(uds, head, **over), status, code)


@pytest.mark.asyncio
async def test_stale_head_and_not_your_turn(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _origin(client)
    _refused(await _open(uds, "msg-001"), 409, "RelayStaleHead")
    other = await _origin(client, "T-O2", nxt="Einstein")
    _refused(await _open(uds, other, origin="T-O2"), 409, "RelayNotYourTurn")
    assert (await _open(uds, head)).status_code == 201


@pytest.mark.asyncio
async def test_depth_two_is_refused(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _origin(client)
    assert (await _open(uds, head)).status_code == 201
    resp = await client.post(
        f"/v1/projects/{PROJECT}/threads/T-NEW/messages",
        json={"type": "answer", "author": "Einstein", "content": "go", "next_participant": "Bohr"},
    )
    child_head = resp.json()["msg"]["msg_id"]
    _refused(
        await _open(uds, child_head, origin="T-NEW", thread_id="T-GRANDCHILD"),
        403,
        "RelayOpenDepthExceeded",
    )


@pytest.mark.asyncio
async def test_duplicate_vs_thread_exists(client: AsyncClient, uds: AsyncClient) -> None:
    head = await _origin(client)
    assert (await _open(uds, head)).status_code == 201
    # Same origin, same head, same persona -> duplicate. (The origin report
    # does not move the head: relay rows are not counted.)
    _refused(await _open(uds, head), 409, "RelayDuplicate")
    # A different origin with a thread of the same name -> ThreadExists.
    other = await _origin(client, "T-O2")
    _refused(await _open(uds, other, origin="T-O2"), 409, "ThreadExists")


@pytest.mark.asyncio
async def test_per_origin_limit(client: AsyncClient) -> None:
    app = _app(relay_open_per_origin_24h=1)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as uds:
        head = await _origin(client)
        assert (await _open(uds, head)).status_code == 201
        resp = await client.post(
            f"/v1/projects/{PROJECT}/threads/T-O/messages",
            json={
                "type": "answer",
                "author": "Einstein",
                "content": "again",
                "next_participant": "Bohr",
            },
        )
        head2 = resp.json()["msg"]["msg_id"]
        resp = await _open(uds, head2, thread_id="T-NEW2")
        _refused(resp, 409, "RelayOpenRateLimited")
        assert resp.json()["details"]["scope"] == "per_origin"


@pytest.mark.asyncio
async def test_window_crossed_during_lock_wait_admits_with_post_lock_time(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The earlier open leaves the 24h window while the global lock is taken.

    Counting with a clock read before the locks would still see it and
    refuse; the route reads the clock after the global lock, so the open is
    admitted and stored with that post-lock time.
    """
    from datetime import datetime, timedelta

    from spirrow_conclair.api import relay_open as relay_open_mod

    app = _app(relay_open_per_origin_24h=1)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as uds:
        head = await _origin(client)
        assert (await _open(uds, head)).status_code == 201
        resp = await client.post(
            f"/v1/projects/{PROJECT}/threads/T-O/messages",
            json={
                "type": "answer",
                "author": "Einstein",
                "content": "again",
                "next_participant": "Bohr",
            },
        )
        head2 = resp.json()["msg"]["msg_id"]

        real_lock = relay_open_mod.take_global_lock
        real_clock = relay_open_mod.clock
        shift = timedelta(hours=25)
        before = real_clock()

        async def waited(session):  # type: ignore[no-untyped-def]
            await real_lock(session)
            # The wait for the global lock outlived the first open's window.
            monkeypatch.setattr(relay_open_mod, "clock", lambda: real_clock() + shift)

        monkeypatch.setattr(relay_open_mod, "take_global_lock", waited)
        resp = await _open(uds, head2, thread_id="T-NEW2")
    assert resp.status_code == 201, resp.text
    view = (await client.get(f"/v1/projects/{PROJECT}/threads/T-NEW2")).json()
    stamp = datetime.fromisoformat(view["messages"][0]["timestamp"])
    assert stamp >= before + shift


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["relay_open_per_origin_24h", "relay_open_global_24h"])
async def test_zero_limit_stops_every_open(client: AsyncClient, setting: str) -> None:
    app = _app(**{setting: 0})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as uds:
        head = await _origin(client)
        _refused(await _open(uds, head), 409, "RelayOpenRateLimited")
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-NEW")
    assert view.status_code == 404


@pytest.mark.asyncio
async def test_two_opens_at_the_global_limit_only_one_passes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v1 §4: the global lock serialises the count, so the edge admits one.

    The two opens are in different projects, so their project advisory locks
    do not serialise them; both are held at a barrier after their own project
    lock and before the global lock, so only the global lock can order them.
    """
    import asyncio

    from spirrow_conclair.api import relay_open as relay_open_mod

    real = relay_open_mod.take_project_locks
    barrier = asyncio.Barrier(2)

    async def held(session, projects):  # type: ignore[no-untyped-def]
        await real(session, projects)
        await asyncio.wait_for(barrier.wait(), timeout=10)

    monkeypatch.setattr(relay_open_mod, "take_project_locks", held)
    other = PROJECT + "-2"
    app = _app(relay_open_global_24h=1)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as uds:
        h1 = await _origin(client, "T-O1")
        h2 = await _origin(client, "T-O2", project=other)
        r1, r2 = await asyncio.gather(
            _open(uds, h1, origin="T-O1", thread_id="T-N1"),
            _open(uds, h2, origin="T-O2", thread_id="T-N2", project=other, path_project=other),
        )
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [201, 409], (r1.text, r2.text)
    loser = r1 if r1.status_code == 409 else r2
    assert loser.json()["error_type"] == "RelayOpenRateLimited"
    assert loser.json()["details"]["scope"] == "global"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [{"title": "a\x00b"}, {"content": "a\x00b"}, {"content": "a\ud800b"}],
)
async def test_nul_or_lone_surrogate_is_refused_before_write(
    client: AsyncClient, uds: AsyncClient, over: dict[str, str]
) -> None:
    head = await _origin(client)
    resp = await _open(uds, head, **over)
    # The NUL cases reach the route's own check; a lone surrogate may already
    # be refused by request validation. Either way: 422 and nothing written.
    assert resp.status_code == 422, resp.text
    if "\x00" in "".join(over.values()):
        assert resp.json()["error_type"] == "RelayIdentifierNotRepresentable", resp.text
    view = await client.get(f"/v1/projects/{PROJECT}/threads/T-NEW")
    assert view.status_code == 404
