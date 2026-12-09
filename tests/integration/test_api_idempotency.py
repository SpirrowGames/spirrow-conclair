"""Keyed chatroom posts end to end (T-conclair-chatroom-post-idempotency-key).

Numbers in the test names' comments refer to the test list in the design
(msg-024 §5): 1-5 inherited from magickit msg-2292 §3 B, 6-11 from
msg-2294 §3 B, 12-18 added on this thread.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spirrow_conclair.services import idempotency as idempotency_svc

P = "p"
OWNER = "alice"

_FALLBACK = {
    "kind": "blocked_on",
    "trigger": {"arm": "thread", "ref": "T-other"},
    "wake": "bob",
    "fallback": {"reason": "owner_unresolved", "owner": "carol", "declared": "done"},
}


async def _open(client: AsyncClient, thread_id: str = "T-1", owner: str = OWNER) -> None:
    r = await client.post(
        f"/v1/projects/{P}/threads",
        json={"thread_id": thread_id, "title": "t", "owner": owner, "propose_content": "start"},
    )
    assert r.status_code == 201, r.text


async def _post(client: AsyncClient, body: dict[str, Any], thread_id: str = "T-1") -> Response:
    return await client.post(f"/v1/projects/{P}/threads/{thread_id}/messages", json=body)


async def _check(
    client: AsyncClient, key: str, request: dict[str, Any], thread_id: str = "T-1"
) -> Response:
    return await client.post(
        f"/v1/projects/{P}/threads/{thread_id}/messages/replay-check",
        json={"idempotency_key": key, "idempotency_request": request},
    )


async def _counts(sf: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    out: dict[str, int] = {}
    async with sf() as s:
        for table in ("threads", "messages", "chatroom_events", "message_idempotency_keys"):
            out[table] = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
    return out


async def _key_row(sf: async_sessionmaker[AsyncSession], key: str) -> Any:
    async with sf() as s:
        return (
            await s.execute(
                text(
                    "SELECT msg_id, request_hash, body_hash FROM message_idempotency_keys "
                    "WHERE idempotency_key = :k"
                ),
                {"k": key},
            )
        ).one()


def _report(content: str = "hello", **extra: Any) -> dict[str, Any]:
    return {"type": "report", "author": OWNER, "content": content, **extra}


def _magickit_request(content: str, **extra: Any) -> dict[str, Any]:
    req: dict[str, Any] = {
        "author": OWNER,
        "msg_type": "report",
        "content": content,
        "closes_thread": None,
        "next_participant": None,
    }
    req.update(extra)
    return req


# ---------------------------------------------------------------------------
# Un-keyed posts are untouched (14, second half)
# ---------------------------------------------------------------------------


async def test_unkeyed_post_writes_no_key_row_and_is_not_replayed(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    r = await _post(client, _report())
    assert r.status_code == 201, r.text
    assert r.json()["replayed"] is False
    assert (await _counts(session_factory))["message_idempotency_keys"] == 0


# ---------------------------------------------------------------------------
# (b) direct call (16)
# ---------------------------------------------------------------------------


async def test_direct_call_first_post_stores_equal_hashes(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    r = await _post(client, _report(idempotency_key="k1"))
    assert r.status_code == 201, r.text
    assert r.json()["replayed"] is False
    row = await _key_row(session_factory, "k1")
    assert row.msg_id == r.json()["msg"]["msg_id"]
    assert row.request_hash == row.body_hash


async def test_direct_call_same_body_is_replayed(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    first = await _post(client, _report(idempotency_key="k1"))
    before = await _counts(session_factory)
    again = await _post(client, _report(idempotency_key="k1"))
    assert again.status_code == 201, again.text
    assert again.json()["replayed"] is True
    assert again.json()["msg"]["msg_id"] == first.json()["msg"]["msg_id"]
    assert await _counts(session_factory) == before


async def test_direct_call_changed_body_is_409(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    await _post(client, _report(idempotency_key="k1"))
    before = await _counts(session_factory)
    r = await _post(client, _report("hello, changed", idempotency_key="k1"))
    assert r.status_code == 409, r.text
    assert r.json()["error_type"] == "IdempotencyKeyReused"
    assert await _counts(session_factory) == before


async def test_direct_call_timestamp_is_not_part_of_the_key(client: AsyncClient) -> None:
    await _open(client)
    await _post(client, _report(idempotency_key="k1", timestamp="2026-01-01T00:00:00Z"))
    r = await _post(client, _report(idempotency_key="k1", timestamp="2026-02-02T00:00:00Z"))
    assert r.status_code == 201, r.text
    assert r.json()["replayed"] is True


async def test_direct_call_replay_check_with_body_as_request_matches(client: AsyncClient) -> None:
    await _open(client)
    first = await _post(client, _report(idempotency_key="k1"))
    r = await _check(client, "k1", _report())
    assert r.status_code == 200, r.text
    assert r.json()["match"]["msg_id"] == first.json()["msg"]["msg_id"]


# ---------------------------------------------------------------------------
# (a) explicit request: first-write check (2, 3, 17)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("req_extra", "body_extra"),
    [
        ({"author": "mallory"}, {}),
        ({"msg_type": "question"}, {}),
        ({"closes_thread": "T-1"}, {}),
        ({"next_participant": "bob"}, {}),
    ],
    ids=["author", "msg_type", "closes_thread", "next_participant"],
)
async def test_fixed_field_mismatch_is_422_and_writes_nothing(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    req_extra: dict[str, Any],
    body_extra: dict[str, Any],
) -> None:
    await _open(client)
    before = await _counts(session_factory)
    r = await _post(
        client,
        _report(
            "hello",
            idempotency_key="k1",
            idempotency_request=_magickit_request("hello", **req_extra),
            **body_extra,
        ),
    )
    assert r.status_code == 422, r.text
    assert r.json()["error_type"] == "IdempotencyRequestMismatch"
    assert await _counts(session_factory) == before


async def test_content_not_starting_with_request_is_422(client: AsyncClient) -> None:
    await _open(client)
    r = await _post(
        client,
        _report(
            "[note] hello", idempotency_key="k1", idempotency_request=_magickit_request("hello")
        ),
    )
    assert r.status_code == 422, r.text
    assert r.json()["details"] == {"field": "content"}


@pytest.mark.parametrize("forbidden", ["idempotency_key", "timestamp", "settled_head_msg_id"])
async def test_forbidden_key_in_request_is_422(client: AsyncClient, forbidden: str) -> None:
    await _open(client)
    r = await _post(
        client,
        _report(
            "hello",
            idempotency_key="k1",
            idempotency_request=_magickit_request("hello", **{forbidden: "x"}),
        ),
    )
    assert r.status_code == 422, r.text
    assert r.json()["details"] == {"field": forbidden}


async def test_missing_fixed_field_in_request_is_422(client: AsyncClient) -> None:
    await _open(client)
    req = _magickit_request("hello")
    del req["next_participant"]
    r = await _post(client, _report("hello", idempotency_key="k1", idempotency_request=req))
    assert r.status_code == 422, r.text
    assert r.json()["details"] == {"field": "next_participant"}


async def _post_raw(client: AsyncClient, raw: str, path: str) -> Response:
    # json.dumps' default ensure_ascii keeps a lone surrogate as the escape
    # "\\ud800", which is valid JSON; httpx's json= would try to UTF-8
    # encode it client-side and fail before sending.
    return await client.post(
        f"/v1/projects/{P}/threads/T-1/messages{path}",
        content=raw.encode("ascii"),
        headers={"content-type": "application/json"},
    )


async def test_keyed_post_with_unpaired_surrogate_in_request_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    before = await _counts(session_factory)
    body = _report(
        "hello",
        idempotency_key="k1",
        idempotency_request=_magickit_request("hello", extra="\ud800"),
    )
    r = await _post_raw(client, json.dumps(body), "")
    assert '"\\ud800"' in json.dumps(body)
    assert r.status_code == 422, r.text
    assert r.json()["error_type"] == "IdempotencyUnencodable"
    assert r.json()["details"] == {"path": '$["extra"]'}
    assert await _counts(session_factory) == before


async def test_keyed_post_with_unpaired_surrogate_in_content_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    # Refused by schema validation of the typed `content` field, before the
    # route body (and the hash) runs.
    await _open(client)
    before = await _counts(session_factory)
    r = await _post_raw(client, json.dumps(_report("hi \udfff", idempotency_key="k1")), "")
    assert r.status_code == 422, r.text
    assert r.json()["error_type"] == "ValidationError"
    assert await _counts(session_factory) == before


@pytest.mark.parametrize("stored", [True, False])
async def test_replay_check_unpaired_surrogate_is_422(client: AsyncClient, stored: bool) -> None:
    await _open(client)
    if stored:
        r = await _post(
            client,
            _report("hello", idempotency_key="k1", idempotency_request=_magickit_request("hello")),
        )
        assert r.status_code == 201, r.text
    raw = json.dumps(
        {
            "idempotency_key": "k1",
            "idempotency_request": _magickit_request("hello", nested={"\ud800": 1}),
        }
    )
    r = await _post_raw(client, raw, "/replay-check")
    assert r.status_code == 422, r.text
    assert r.json()["error_type"] == "IdempotencyUnencodable"
    assert r.json()["details"] == {"path": '$["nested"].<key>'}


# ---------------------------------------------------------------------------
# (a) retry to the post route (6-9) and replay-check on rewrites (10, 5)
# ---------------------------------------------------------------------------


async def test_rewritten_post_same_request_and_body_is_replayed(client: AsyncClient) -> None:
    await _open(client)
    body = _report(
        "hello\n\n[note X]", idempotency_key="k1", idempotency_request=_magickit_request("hello")
    )
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    again = await _post(client, body)
    assert again.status_code == 201, again.text
    assert again.json()["replayed"] is True
    assert again.json()["msg"]["msg_id"] == first.json()["msg"]["msg_id"]


async def test_same_request_different_text_after_note_is_409(client: AsyncClient) -> None:
    await _open(client)
    req = _magickit_request("hello")
    await _post(client, _report("hello\n\n[note X]", idempotency_key="k1", idempotency_request=req))
    r = await _post(
        client, _report("hello\n\n[note X] Y", idempotency_key="k1", idempotency_request=req)
    )
    assert r.status_code == 409, r.text
    assert r.json()["error_type"] == "IdempotencyKeyReused"


async def test_empty_request_content_with_any_appended_text_is_409(client: AsyncClient) -> None:
    await _open(client)
    req = _magickit_request("")
    first = await _post(client, _report("anything", idempotency_key="k1", idempotency_request=req))
    assert first.status_code == 201, first.text
    r = await _post(
        client, _report("something else", idempotency_key="k1", idempotency_request=req)
    )
    assert r.status_code == 409, r.text


async def test_different_fallback_value_is_409(client: AsyncClient) -> None:
    await _open(client)
    await _open(client, "T-other")
    req = _magickit_request("hello", disposition={"kind": "done"})
    first = await _post(
        client,
        _report("hello", disposition=_FALLBACK, idempotency_key="k1", idempotency_request=req),
    )
    assert first.status_code == 201, first.text
    other = {**_FALLBACK, "fallback": {**_FALLBACK["fallback"], "owner": "dave"}}
    r = await _post(
        client, _report("hello", disposition=other, idempotency_key="k1", idempotency_request=req)
    )
    assert r.status_code == 409, r.text


async def test_different_request_same_body_is_409(client: AsyncClient) -> None:
    await _open(client)
    await _post(
        client,
        _report("hello", idempotency_key="k1", idempotency_request=_magickit_request("hello")),
    )
    r = await _post(
        client, _report("hello", idempotency_key="k1", idempotency_request=_magickit_request("hel"))
    )
    assert r.status_code == 409, r.text


async def test_replay_check_matches_rewritten_posts_on_request_alone(client: AsyncClient) -> None:
    await _open(client)
    await _open(client, "T-other")
    req = _magickit_request("hello", disposition={"kind": "done"})
    first = await _post(
        client,
        _report(
            "hello\n\n[note]", disposition=_FALLBACK, idempotency_key="k1", idempotency_request=req
        ),
    )
    assert first.status_code == 201, first.text
    r = await _check(client, "k1", req)
    assert r.status_code == 200, r.text
    assert r.json()["match"]["msg_id"] == first.json()["msg"]["msg_id"]


async def test_replay_check_with_different_request_is_409(client: AsyncClient) -> None:
    await _open(client)
    await _post(
        client,
        _report("hello", idempotency_key="k1", idempotency_request=_magickit_request("hello")),
    )
    r = await _check(client, "k1", _magickit_request("bye"))
    assert r.status_code == 409, r.text
    assert r.json()["error_type"] == "IdempotencyKeyReused"


async def test_replay_check_absent(client: AsyncClient) -> None:
    await _open(client)
    r = await _check(client, "never", _magickit_request("hello"))
    assert r.status_code == 200, r.text
    assert r.json() == {"absent": True}


async def test_replay_check_writes_nothing(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    req = _magickit_request("hello")
    await _post(client, _report("hello", idempotency_key="k1", idempotency_request=req))
    before = await _counts(session_factory)
    assert (await _check(client, "k1", req)).status_code == 200
    assert (await _check(client, "k1", _magickit_request("x"))).status_code == 409
    assert (await _check(client, "k2", req)).status_code == 200
    assert await _counts(session_factory) == before


# ---------------------------------------------------------------------------
# (a) then (b) under one key (18)
# ---------------------------------------------------------------------------


async def test_explicit_then_direct_under_one_key_is_409(client: AsyncClient) -> None:
    await _open(client)
    await _post(
        client,
        _report("hello", idempotency_key="k1", idempotency_request=_magickit_request("hello")),
    )
    r = await _post(client, _report("hello", idempotency_key="k1"))
    assert r.status_code == 409, r.text


# ---------------------------------------------------------------------------
# Scope (14)
# ---------------------------------------------------------------------------


async def test_same_key_in_another_thread_does_not_interfere(client: AsyncClient) -> None:
    await _open(client, "T-1")
    await _open(client, "T-2")
    a = await _post(client, _report(idempotency_key="k1"), thread_id="T-1")
    b = await _post(client, _report("different", idempotency_key="k1"), thread_id="T-2")
    assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
    assert b.json()["replayed"] is False
    assert a.json()["msg"]["msg_id"] != b.json()["msg"]["msg_id"]
    assert (await _check(client, "k1", _report(), thread_id="T-2")).status_code == 409


# ---------------------------------------------------------------------------
# Close retried after the thread resolved (13)
# ---------------------------------------------------------------------------


async def test_close_retry_on_resolved_thread_is_replayed_and_writes_nothing(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _open(client)
    body = {
        "type": "decide",
        "author": OWNER,
        "content": "done",
        "closes_thread": "T-1",
        "idempotency_key": "close-1",
    }
    first = await _post(client, body)
    assert first.status_code == 201, first.text
    assert first.json()["thread_status_changed_to"] == "resolved"
    before = await _counts(session_factory)

    again = await _post(client, body)
    assert again.status_code == 201, again.text
    assert again.json()["replayed"] is True
    assert again.json()["msg"]["msg_id"] == first.json()["msg"]["msg_id"]
    assert again.json()["thread_status_changed_to"] is None
    assert await _counts(session_factory) == before


async def test_unkeyed_post_to_resolved_thread_is_still_refused(client: AsyncClient) -> None:
    await _open(client)
    body = {"type": "decide", "author": OWNER, "content": "done", "closes_thread": "T-1"}
    assert (await _post(client, body)).status_code == 201
    r = await _post(client, body)
    assert r.status_code == 409
    assert r.json()["error_type"] == "ChatroomThreadResolvedError"


async def test_new_key_on_resolved_thread_is_still_refused(client: AsyncClient) -> None:
    await _open(client)
    body = {"type": "decide", "author": OWNER, "content": "done", "closes_thread": "T-1"}
    assert (await _post(client, {**body, "idempotency_key": "a"})).status_code == 201
    r = await _post(client, _report(idempotency_key="b"))
    assert r.status_code == 409
    assert r.json()["error_type"] == "ChatroomThreadResolvedError"


# ---------------------------------------------------------------------------
# replay-check values for every first-write route (1, 12; design msg-022 §0)
# ---------------------------------------------------------------------------


async def _close_and_check(client: AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    await _open(client)
    first = await _post(client, {**body, "idempotency_key": "k"})
    assert first.status_code == 201, first.text
    request = {k: v for k, v in body.items() if k not in ("timestamp",)}
    r = await _check(client, "k", request)
    assert r.status_code == 200, r.text
    match = r.json()["match"]
    assert set(match) == {
        "msg_id",
        "author",
        "closes_thread",
        "owner_override",
        "close_sanction_kind",
    }
    assert match["msg_id"] == first.json()["msg"]["msg_id"]
    return match


async def test_owner_close_with_override_true_reads_back_false_and_null(
    client: AsyncClient,
) -> None:
    # A human closing their own thread: Magickit sends owner_override=true,
    # Conclair records nothing (the override did not apply).
    match = await _close_and_check(
        client,
        {
            "type": "decide",
            "author": OWNER,
            "content": "c",
            "closes_thread": "T-1",
            "owner_override": True,
        },
    )
    assert match == {
        "msg_id": match["msg_id"],
        "author": OWNER,
        "closes_thread": "T-1",
        "owner_override": False,
        "close_sanction_kind": None,
    }


async def test_owner_plain_close_reads_back_false_and_null(client: AsyncClient) -> None:
    match = await _close_and_check(
        client, {"type": "decide", "author": OWNER, "content": "c", "closes_thread": "T-1"}
    )
    assert match["owner_override"] is False
    assert match["close_sanction_kind"] is None


async def test_non_owner_override_without_sanction_reads_back_unspecified(
    client: AsyncClient,
) -> None:
    # Both "human closes an ownerless thread" and "ledger close without
    # enough GitHub evidence" arrive here as a non-owner override with no
    # sanction (magickit msg-2326 §1 (a)(b)).
    match = await _close_and_check(
        client,
        {
            "type": "decide",
            "author": "Takahito",
            "content": "c",
            "closes_thread": "T-1",
            "owner_override": True,
        },
    )
    assert match["author"] == "Takahito"
    assert match["owner_override"] is True
    assert match["close_sanction_kind"] == "unspecified"


async def test_sanctioned_force_close_reads_back_its_kind(client: AsyncClient) -> None:
    match = await _close_and_check(
        client,
        {
            "type": "decide",
            "author": "Takahito",
            "content": "c",
            "closes_thread": "T-1",
            "owner_override": True,
            "owner_override_reason": "stuck",
            "close_sanction": {"kind": "human_override", "reason": "stuck"},
        },
    )
    assert match["owner_override"] is True
    assert match["close_sanction_kind"] == "human_override"


async def test_ledger_close_reads_back_pr_gate_ledger(client: AsyncClient) -> None:
    match = await _close_and_check(
        client,
        {
            "type": "decide",
            "author": "pr-gate",
            "content": "c",
            "closes_thread": "T-1",
            "owner_override": True,
            "close_sanction": {
                "kind": "pr_gate_ledger",
                "pr": "o/r#1",
                "merged_head": "abc",
                "approving_review_id": "1",
            },
        },
    )
    assert match["close_sanction_kind"] == "pr_gate_ledger"


async def test_non_close_post_reads_back_nulls(client: AsyncClient) -> None:
    match = await _close_and_check(client, _report())
    assert match["closes_thread"] is None
    assert match["owner_override"] is False
    assert match["close_sanction_kind"] is None


# ---------------------------------------------------------------------------
# Same key sent concurrently (15).
#
# The two requests must overlap between the key lookup and the commit: the
# first holds the thread row lock with no key row committed yet while the
# second is already asking for that lock. So the pause sits *behind* the lock,
# at the key lookup (`idempotency_svc.find_key`, first call only), and the
# first request is released only once Postgres reports the second as blocked
# by the first's backend on a `FOR UPDATE` row-lock wait. The oracle is
# Postgres's own answer (`pg_blocking_pids`), not elapsed time; the sleep in
# the probe loop only yields the event loop. This is the same probe as
# `test_settled_disposition_cas_race.py::_wait_until_blocked_by`. The test
# itself is the third party that releases the holder, so there is no circular
# wait (the reason `test_api_double_close_race.py` keeps its seam in front of
# the lock does not apply here).
# ---------------------------------------------------------------------------

_PROBE_DEADLINE_SEC = 15.0
_ROW_LOCK_WAIT_EVENTS = frozenset({"transactionid", "tuple"})


@dataclass
class _LockedPause:
    first_locked: asyncio.Event
    release_first: asyncio.Event
    holder_pid: int | None = None
    calls: int = 0


def _pause_first_key_lookup(monkeypatch: pytest.MonkeyPatch) -> _LockedPause:
    real = idempotency_svc.find_key
    pause = _LockedPause(first_locked=asyncio.Event(), release_first=asyncio.Event())

    async def wrapped(session: AsyncSession, **kwargs: Any) -> Any:
        pause.calls += 1
        if pause.calls == 1:
            # Called right after `refresh(thread, with_for_update=True)`, so
            # this backend holds the thread row lock while it waits here.
            pause.holder_pid = (
                await session.execute(text("SELECT pg_backend_pid()"))
            ).scalar_one()
            pause.first_locked.set()
            await pause.release_first.wait()
        return await real(session, **kwargs)

    monkeypatch.setattr(idempotency_svc, "find_key", wrapped)
    return pause


async def _wait_until_blocked_by(
    session_factory: async_sessionmaker[AsyncSession],
    holder_pid: int,
    waiter: asyncio.Task[Response],
) -> dict[str, Any]:
    """The backend Postgres reports as blocked by ``holder_pid``.

    Fails if the waiter finishes without ever blocking, or if Postgres reports
    nothing within the deadline.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PROBE_DEADLINE_SEC
    async with session_factory() as probe:
        while True:
            if waiter.done():
                resp = waiter.result()
                pytest.fail(
                    "the second request finished without waiting on the first "
                    f"request's row lock: {resp.status_code} {resp.text}"
                )
            rows = (
                (
                    await probe.execute(
                        text(
                            "SELECT pid, wait_event_type, wait_event, query "
                            "FROM pg_stat_activity "
                            "WHERE :holder = ANY(pg_blocking_pids(pid))"
                        ),
                        {"holder": holder_pid},
                    )
                )
                .mappings()
                .all()
            )
            await probe.rollback()  # each poll is its own snapshot
            if rows:
                (row,) = rows
                return dict(row)
            if loop.time() > deadline:
                pytest.fail(
                    f"no backend reported as blocked by pid {holder_pid} within "
                    f"{_PROBE_DEADLINE_SEC}s"
                )
            await asyncio.sleep(0.01)


async def test_concurrent_same_key_one_writes_one_replays(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _open(client)
    pause = _pause_first_key_lookup(monkeypatch)
    body = {
        "type": "decide",
        "author": OWNER,
        "content": "done",
        "closes_thread": "T-1",
        "idempotency_key": "k",
    }

    task_first = asyncio.create_task(_post(client, body))
    task_second: asyncio.Task[Response] | None = None
    try:
        await asyncio.wait_for(pause.first_locked.wait(), _PROBE_DEADLINE_SEC)
        assert pause.holder_pid is not None
        # The first request holds the thread row lock and has looked up
        # nothing yet; no key row is committed.
        assert (await _counts(session_factory))["message_idempotency_keys"] == 0

        task_second = asyncio.create_task(_post(client, body))
        blocked = await _wait_until_blocked_by(session_factory, pause.holder_pid, task_second)
        assert blocked["wait_event_type"] == "Lock", blocked
        assert blocked["wait_event"] in _ROW_LOCK_WAIT_EVENTS, blocked
        assert "FOR UPDATE" in blocked["query"].upper(), blocked
    finally:
        pause.release_first.set()

    first = await task_first
    assert task_second is not None
    second = await task_second

    assert first.status_code == 201, first.text
    assert first.json()["replayed"] is False
    assert second.status_code == 201, second.text
    assert second.json()["replayed"] is True
    assert second.json()["msg"]["msg_id"] == first.json()["msg"]["msg_id"]
    assert pause.calls == 2  # the second request reached the lookup after the lock
    counts = await _counts(session_factory)
    assert counts["messages"] == 2  # propose + one close
    assert counts["message_idempotency_keys"] == 1
