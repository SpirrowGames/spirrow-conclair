"""Stage-2 relay open: approve / reject / GET open-requests, and the Obj-1-6 races.

spirrow-magickit/T-chatroom-relay-open-thread v1 §2 / §4 as revised by v2
(msg-2309, Obj-1-1 / 1-2 / 1-4 / 1-6). Races hold one side *after* it has
taken its locks (a seam on ``take_global_lock``) so the other side queues on
the origin row, or hold it *before* its row lock so the other side commits
first.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from spirrow_conclair.api import messages as messages_mod
from spirrow_conclair.api import relay_open as relay_open_mod
from spirrow_conclair.api import relay_open_decide as decide_mod
from spirrow_conclair.services.open_request import OpenRequest

A = "proj-a"
B = "proj-b"
RELAY = "tailnet:magickit-relay"
APPROVER = "tailnet:takahito"


@pytest.fixture
async def uds(client: AsyncClient) -> AsyncIterator[AsyncClient]:
    from spirrow_conclair.config import get_settings
    from spirrow_conclair.principal_app import create_principal_app

    settings = get_settings().model_copy(update={"relay_principal": RELAY})
    app = create_principal_app(settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as c:
        yield c


def _req(project: str = B, thread_id: str = "T-NEW") -> dict[str, str]:
    return {
        "project": project,
        "thread_id": thread_id,
        "title": "cross-project",
        "content": "line 1\n```code```\n  trailing  \nNEXT: Bohr",
    }


async def _thread(client: AsyncClient, project: str, thread_id: str) -> None:
    resp = await client.post(
        f"/v1/projects/{project}/threads",
        json={"thread_id": thread_id, "title": "t", "owner": "Fermi", "propose_content": "p"},
    )
    assert resp.status_code == 201, resp.text


async def _post(client: AsyncClient, project: str, thread_id: str, content: str, **kw: Any) -> str:
    resp = await client.post(
        f"/v1/projects/{project}/threads/{thread_id}/messages",
        json={"type": "answer", "author": "Bohr", "content": content, **kw},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["msg"]["msg_id"]  # type: ignore[no-any-return]


def _request_body(req: dict[str, str]) -> str:
    return (
        "please open\n<!-- mindwire:open-request v1 -->\n```json\n"
        f"{json.dumps(req, ensure_ascii=False)}\n```\nNEXT: Einstein"
    )


async def _setup(
    client: AsyncClient,
    *,
    origin_project: str = A,
    origin: str = "T-O",
    dest: str = B,
    thread_id: str = "T-NEW",
) -> tuple[str, str]:
    """Origin thread with one request; the destination project has a thread."""
    await _thread(client, origin_project, origin)
    if (await client.get(f"/v1/projects/{dest}/threads/T-SEED")).status_code == 404:
        await _thread(client, dest, "T-SEED")
    req = _req(dest, thread_id)
    msg_id = await _post(client, origin_project, origin, _request_body(req), role="proposer")
    return msg_id, OpenRequest(**req).sha256()


def _decision(msg_id: str, sha: str, *, project: str = A, origin: str = "T-O", **over: Any):  # type: ignore[no-untyped-def]
    body = {
        "origin_project": project,
        "origin_thread": origin,
        "request_msg_id": msg_id,
        "request_sha256": sha,
        "authenticated_principal": APPROVER,
    }
    body.update(over)
    return body


async def _approve(uds: AsyncClient, msg_id: str, sha: str, **kw: Any):  # type: ignore[no-untyped-def]
    return await uds.post("/v1/relay-open-requests/approve", json=_decision(msg_id, sha, **kw))


async def _reject(uds: AsyncClient, msg_id: str, sha: str, **kw: Any):  # type: ignore[no-untyped-def]
    return await uds.post("/v1/relay-open-requests/reject", json=_decision(msg_id, sha, **kw))


def _refused(resp, status: int, code: str) -> None:  # type: ignore[no-untyped-def]
    assert resp.status_code == status, resp.text
    assert resp.json()["error_type"] == code, resp.text


async def _dest_exists(client: AsyncClient, project: str = B, thread_id: str = "T-NEW") -> bool:
    return (await client.get(f"/v1/projects/{project}/threads/{thread_id}")).status_code == 200


# --- happy paths -------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_opens_byte_exact_thread_and_reports(
    client: AsyncClient, uds: AsyncClient
) -> None:
    msg_id, sha = await _setup(client)
    # The head moving on does not invalidate the request (v1 §2 req. 10).
    await _post(client, A, "T-O", "a later reply")
    resp = await _approve(uds, msg_id, sha)
    assert resp.status_code == 201, resp.text
    view = (await client.get(f"/v1/projects/{B}/threads/T-NEW")).json()
    assert view["thread"]["owner"] == "Bohr"
    assert view["thread"]["tags"] == ["relay-opened"]
    [first] = view["messages"]
    header, rest = first["content"].split("\n", 1)
    assert header == (
        f"<!-- mindwire:relay-open v1 origin={A}/T-O head={msg_id} persona=Bohr via=approved -->"
    )
    assert rest == _req()["content"]
    origin = (await client.get(f"/v1/projects/{A}/threads/T-O")).json()
    assert origin["messages"][-1]["content"] == f"起票: {B}/T-NEW"
    listed = (await client.get(f"/v1/projects/{A}/threads/T-O/open-requests")).json()
    [entry] = listed["requests"]
    assert entry["status"] == "approved"
    assert entry["request_sha256"] == sha
    assert entry["later_posts"] >= 1


@pytest.mark.asyncio
async def test_reject_then_stale_card_approve_is_already_decided(
    client: AsyncClient, uds: AsyncClient
) -> None:
    msg_id, sha = await _setup(client)
    assert (await _reject(uds, msg_id, sha)).status_code == 201
    _refused(await _approve(uds, msg_id, sha), 409, "RelayRequestAlreadyDecided")
    _refused(await _reject(uds, msg_id, sha), 409, "RelayRequestAlreadyDecided")
    assert not await _dest_exists(client)


@pytest.mark.asyncio
async def test_same_request_number_in_two_origins_both_approve(
    client: AsyncClient, uds: AsyncClient
) -> None:
    """Obj-1-6: origins A and B both asking from the same msg number."""
    await _thread(client, A, "T-O")
    await _thread(client, "proj-c", "T-O")
    await _thread(client, B, "T-SEED")
    req1, req2 = _req(B, "T-N1"), _req(B, "T-N2")
    m1 = await _post(client, A, "T-O", _request_body(req1), role="proposer")
    m2 = await _post(client, "proj-c", "T-O", _request_body(req2), role="proposer")
    assert m1 == m2
    r1 = await _approve(uds, m1, OpenRequest(**req1).sha256())
    r2 = await _approve(uds, m2, OpenRequest(**req2).sha256(), project="proj-c")
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text


# --- refusals ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [RELAY, "google:a@example.com"], ids=["relay", "google"])
async def test_non_person_principal_is_refused(
    client: AsyncClient, uds: AsyncClient, principal: str
) -> None:
    msg_id, sha = await _setup(client)
    _refused(
        await _approve(uds, msg_id, sha, authenticated_principal=principal),
        403,
        "RelayDecisionPrincipalNotAllowed",
    )


@pytest.mark.asyncio
async def test_sha_mismatch_withdrawn_terminal_missing_project(
    client: AsyncClient, uds: AsyncClient
) -> None:
    msg_id, sha = await _setup(client)
    _refused(await _approve(uds, msg_id, "0" * 64), 409, "RelayRequestShaMismatch")
    await _post(client, A, "T-O", f"<!-- mindwire:open-request-withdraw {msg_id} -->")
    _refused(await _approve(uds, msg_id, sha), 409, "RelayRequestWithdrawn")

    await _thread(client, A, "T-O2")
    req = _req("proj-nowhere", "T-X")
    m2 = await _post(client, A, "T-O2", _request_body(req), role="proposer")
    _refused(
        await _approve(uds, m2, OpenRequest(**req).sha256(), origin="T-O2"),
        409,
        "RelayOpenProjectNotFound",
    )
    closed = await client.post(
        f"/v1/projects/{A}/threads/T-O2/close", json={"summary_content": "s", "author": "Fermi"}
    )
    assert closed.status_code == 201, closed.text
    _refused(
        await _approve(uds, m2, OpenRequest(**req).sha256(), origin="T-O2"),
        409,
        "RelayOriginTerminal",
    )


def _ttl_one_day():  # type: ignore[no-untyped-def]
    from spirrow_conclair.config import get_settings

    return get_settings().model_copy(
        update={"relay_principal": RELAY, "relay_open_request_ttl_days": 1}
    )


def _shift_clock(monkeypatch: pytest.MonkeyPatch, days: int) -> None:
    real = relay_open_mod.datetime
    shift = relay_open_mod.timedelta(days=days)
    monkeypatch.setattr(relay_open_mod, "clock", lambda: real.now(relay_open_mod.UTC) + shift)


@pytest.mark.asyncio
async def test_expired_request_same_ttl_on_card_and_decision(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card and the decision routes judge expiry with the app's one TTL."""
    from spirrow_conclair.main import create_app
    from spirrow_conclair.principal_app import create_principal_app

    msg_id, sha = await _setup(client)
    settings = _ttl_one_day()
    _shift_clock(monkeypatch, 2)
    uds_app = create_principal_app(settings)
    tcp_app = create_app(settings)
    async with (
        AsyncClient(transport=ASGITransport(app=uds_app), base_url="http://p") as uds,
        AsyncClient(transport=ASGITransport(app=tcp_app), base_url="http://t") as tcp,
    ):
        listed = (await tcp.get(f"/v1/projects/{A}/threads/T-O/open-requests")).json()
        assert [r["status"] for r in listed["requests"]] == ["expired"]
        _refused(await _approve(uds, msg_id, sha), 409, "RelayRequestExpired")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_request_expiring_during_lock_wait_is_refused(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Pending when the origin lock is taken, expired once every lock is held."""
    from spirrow_conclair.principal_app import create_principal_app

    msg_id, sha = await _setup(client)
    real = decide_mod.take_global_lock

    async def waited(session):  # type: ignore[no-untyped-def]
        await real(session)
        _shift_clock(monkeypatch, 2)  # the wait for the locks outlived the TTL

    monkeypatch.setattr(decide_mod, "take_global_lock", waited)
    app = create_principal_app(_ttl_one_day())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://p") as uds:
        call = _approve if decision == "approve" else _reject
        _refused(await call(uds, msg_id, sha), 409, "RelayRequestExpired")
    assert not await _dest_exists(client)


@pytest.mark.asyncio
async def test_malformed_unicode_request_does_not_break_the_listing(
    client: AsyncClient, uds: AsyncClient
) -> None:
    msg_id, sha = await _setup(client)
    bad = (
        "<!-- mindwire:open-request v1 -->\n```json\n"
        '{"project":"proj-b","thread_id":"T-X","title":"t","content":"x\\ud800"}'
        "\n```"
    )
    bad_id = await _post(client, A, "T-O", bad, role="proposer")
    listed = await client.get(f"/v1/projects/{A}/threads/T-O/open-requests")
    assert listed.status_code == 200, listed.text
    by_id = {r["msg_id"]: r for r in listed.json()["requests"]}
    assert by_id[msg_id]["status"] == "pending"
    assert by_id[bad_id]["status"] == "invalid"
    assert by_id[bad_id]["invalid"] == "malformed_unicode"
    _refused(await _approve(uds, bad_id, "0" * 64), 422, "RelayRequestNotFound")


@pytest.mark.asyncio
async def test_request_by_non_proposer_is_not_a_request(
    client: AsyncClient, uds: AsyncClient
) -> None:
    await _thread(client, A, "T-O")
    await _thread(client, B, "T-SEED")
    req = _req()
    msg_id = await _post(client, A, "T-O", _request_body(req), role="implementer")
    _refused(await _approve(uds, msg_id, OpenRequest(**req).sha256()), 422, "RelayRequestNotFound")
    listed = (await client.get(f"/v1/projects/{A}/threads/T-O/open-requests")).json()
    assert [r["status"] for r in listed["requests"]] == ["invalid"]
    assert listed["requests"][0]["invalid"] == "role_not_proposer"


# --- Obj-1-6 races -------------------------------------------------------------


class _Hold:
    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()


def _hold_after_locks(monkeypatch: pytest.MonkeyPatch) -> _Hold:
    """The first decision pauses holding every lock it takes."""
    real = decide_mod.take_global_lock
    hold = _Hold()
    calls = {"n": 0}

    async def wrapped(session):  # type: ignore[no-untyped-def]
        await real(session)
        calls["n"] += 1
        if calls["n"] == 1:
            hold.entered.set()
            await hold.release.wait()

    monkeypatch.setattr(decide_mod, "take_global_lock", wrapped)
    return hold


@pytest.mark.asyncio
@pytest.mark.parametrize("competitor", ["reject", "withdraw", "close"])
async def test_approve_first_then_competitor(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch, competitor: str
) -> None:
    """Approval holds the origin row; the competitor queues and runs after it."""
    msg_id, sha = await _setup(client)
    hold = _hold_after_locks(monkeypatch)
    approve_task = asyncio.create_task(_approve(uds, msg_id, sha))
    await asyncio.wait_for(hold.entered.wait(), 10)
    if competitor == "reject":
        other = asyncio.create_task(_reject(uds, msg_id, sha))
    elif competitor == "withdraw":
        other = asyncio.create_task(
            client.post(
                f"/v1/projects/{A}/threads/T-O/messages",
                json={
                    "type": "answer",
                    "author": "Bohr",
                    "content": f"<!-- mindwire:open-request-withdraw {msg_id} -->",
                },
            )
        )
    else:
        other = asyncio.create_task(
            client.post(
                f"/v1/projects/{A}/threads/T-O/close",
                json={"summary_content": "s", "author": "Fermi"},
            )
        )
    await asyncio.sleep(0.3)
    assert not other.done()  # queued on the origin row
    hold.release.set()
    assert (await asyncio.wait_for(approve_task, 10)).status_code == 201
    result = await asyncio.wait_for(other, 10)
    if competitor == "reject":
        _refused(result, 409, "RelayRequestAlreadyDecided")
    else:
        assert result.status_code == 201, result.text
    assert await _dest_exists(client)


def _hold_before_row_lock(monkeypatch: pytest.MonkeyPatch) -> _Hold:
    real = messages_mod.lock_thread
    hold = _Hold()
    calls = {"n": 0}

    async def wrapped(session, thread):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            hold.entered.set()
            await hold.release.wait()
        return await real(session, thread)

    monkeypatch.setattr(messages_mod, "lock_thread", wrapped)
    return hold


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("competitor", "code"),
    [
        ("reject", "RelayRequestAlreadyDecided"),
        ("withdraw", "RelayRequestWithdrawn"),
        ("close", "RelayOriginTerminal"),
    ],
)
async def test_competitor_first_then_approve_is_refused(
    client: AsyncClient,
    uds: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    competitor: str,
    code: str,
) -> None:
    msg_id, sha = await _setup(client)
    hold = _hold_before_row_lock(monkeypatch)
    approve_task = asyncio.create_task(_approve(uds, msg_id, sha))
    await asyncio.wait_for(hold.entered.wait(), 10)
    if competitor == "reject":
        resp = await _reject(uds, msg_id, sha)
    elif competitor == "withdraw":
        resp = await client.post(
            f"/v1/projects/{A}/threads/T-O/messages",
            json={
                "type": "answer",
                "author": "Bohr",
                "content": f"<!-- mindwire:open-request-withdraw {msg_id} -->",
            },
        )
    else:
        resp = await client.post(
            f"/v1/projects/{A}/threads/T-O/close",
            json={"summary_content": "s", "author": "Fermi"},
        )
    assert resp.status_code == 201, resp.text
    hold.release.set()
    _refused(await asyncio.wait_for(approve_task, 10), 409, code)
    assert not await _dest_exists(client)


@pytest.mark.asyncio
async def test_opposite_direction_approvals_do_not_deadlock(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A->B and B->A, both past their row lock before either takes a project lock."""
    m_ab, sha_ab = await _setup(client, origin_project=A, origin="T-AB", dest=B, thread_id="T-1")
    m_ba, sha_ba = await _setup(client, origin_project=B, origin="T-BA", dest=A, thread_id="T-2")
    real = decide_mod.take_project_locks
    arrived = {"n": 0}
    both = asyncio.Event()

    async def wrapped(session, projects):  # type: ignore[no-untyped-def]
        arrived["n"] += 1
        if arrived["n"] == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 10)
        await real(session, projects)

    monkeypatch.setattr(decide_mod, "take_project_locks", wrapped)
    r1, r2 = await asyncio.wait_for(
        asyncio.gather(
            _approve(uds, m_ab, sha_ab, origin="T-AB"),
            _approve(uds, m_ba, sha_ba, project=B, origin="T-BA"),
        ),
        20,
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text


# --- atomicity -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_report_failure_leaves_nothing(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    msg_id, sha = await _setup(client)

    async def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("injected report failure")

    monkeypatch.setattr(decide_mod, "_report", boom)
    with pytest.raises(RuntimeError, match="injected"):
        await _approve(uds, msg_id, sha)
    assert not await _dest_exists(client)
    listed = (await client.get(f"/v1/projects/{A}/threads/T-O/open-requests")).json()
    assert listed["requests"][0]["status"] == "pending"


@pytest.mark.asyncio
async def test_stage1_report_failure_leaves_nothing(
    client: AsyncClient, uds: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _thread(client, A, "T-O")
    head = await _post(client, A, "T-O", "go", next_participant="Bohr")

    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("injected report failure")

    monkeypatch.setattr(relay_open_mod.messages_api, "post_message_in_session", boom)
    with pytest.raises(RuntimeError, match="injected"):
        await uds.post(
            f"/v1/projects/{A}/threads/T-O/relay-open",
            json={
                "head_msg_id": head,
                "persona": "Bohr",
                "project": A,
                "thread_id": "T-NEW",
                "title": "t",
                "content": "c",
                "authenticated_principal": RELAY,
            },
        )
    assert not await _dest_exists(client, A, "T-NEW")
