"""``tier_c`` end-to-end: persisted, read back on every read path, verbatim.

Design: spirrow-conclair/T-conclair-message-tier-c-field v2 (msg-339). Before
migration 0020 Conclair dropped ``tier_c`` silently (no field on
``PostMessageRequest``, pydantic's default ``extra='ignore'``).

* T1 round trip: the POST response, ``GET`` thread (full), and ``GET``
  thread in summary mode (the decide msg of a resolved thread) return the
  value exactly as sent. Conclair has no other message read route.
* T2 absent: no ``tier_c`` -> null in the response and SQL NULL in the row.
* T3 load: three 1 MiB ``tier_c`` strings (UTF-8 bytes) next to a 1 MiB
  body are not refused for size and survive the round trip. This is NOT the A7 boundary
  check: the limits and their unit are Magickit's, and that check lives on
  spirrow-magickit/T-chatroom-post-tier-c-field (v2 Obj-1-1 = cut).
* T4 floor: a non-object is 422 and writes nothing; the DB CHECK refuses it
  from a writer that bypasses the API.
* T5 idempotency: ``tier_c`` is part of a key's body_hash.

Comparisons use ``json.dumps(sort_keys=True)``: ``True == 1 == 1.0`` in
Python, so ``==`` would miss a coercion.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.models import Message

TIER_C: dict[str, Any] = {
    "v": 1,
    "labels": ["security", "cost"],
    "ask": "  承認しますか？ \n",
    "security_basis": {"mode": "exposure", "text": " src/x.py:12 "},
}

#: U+1D11E MUSICAL SYMBOL G CLEF: 4 bytes in UTF-8, so 262,144 of them are
#: exactly 1 MiB (msg-340 advisory 2).
WIDE_CHAR = "\U0001d11e"
MIB = 1024 * 1024


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


async def _open(client: AsyncClient, thread_id: str = "T-1", owner: str = "alice") -> None:
    r = await client.post(
        "/v1/projects/p/threads",
        json={"thread_id": thread_id, "title": "t", "owner": owner, "propose_content": "s"},
    )
    assert r.status_code == 201, r.text


async def _messages(
    client: AsyncClient, thread_id: str = "T-1", **params: str
) -> list[dict[str, Any]]:
    r = await client.get(f"/v1/projects/p/threads/{thread_id}", params=params)
    assert r.status_code == 200, r.text
    return list(r.json()["messages"])


async def _post(client: AsyncClient, thread_id: str = "T-1", **body: Any) -> Any:
    return await client.post(
        f"/v1/projects/p/threads/{thread_id}/messages",
        json={"author": "alice", "content": "c", **body},
    )


# --- T1 round trip -----------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [TIER_C, {**TIER_C, "v": True}, {**TIER_C, "v": 1.0}],
    ids=["full", "v-true", "v-float"],
)
async def test_round_trip_on_post_response_and_get_thread(
    client: AsyncClient, value: dict[str, Any]
) -> None:
    await _open(client)
    r = await _post(client, type="handoff", tier_c=value)
    assert r.status_code == 201, r.text
    assert _canon(r.json()["msg"]["tier_c"]) == _canon(value)
    assert _canon((await _messages(client))[-1]["tier_c"]) == _canon(value)


async def test_round_trip_on_summary_mode(client: AsyncClient) -> None:
    await _open(client)
    r = await _post(client, type="decide", closes_thread="T-1", tier_c=TIER_C)
    assert r.status_code == 201, r.text
    summary = await _messages(client, mode="summary")
    assert [m["msg_id"] for m in summary] == [r.json()["msg"]["msg_id"]]
    assert _canon(summary[0]["tier_c"]) == _canon(TIER_C)


# --- T2 absent ---------------------------------------------------------------


async def test_omitted_is_null_and_sql_null(client: AsyncClient, db_session: AsyncSession) -> None:
    await _open(client)
    r = await _post(client, type="report")
    assert r.status_code == 201, r.text
    assert r.json()["msg"]["tier_c"] is None
    msgs = await _messages(client)
    assert all(m["tier_c"] is None for m in msgs)
    sql_nulls = await db_session.scalar(text("SELECT count(*) FROM messages WHERE tier_c IS NULL"))
    assert sql_nulls == len(msgs)


async def test_explicit_null_is_sql_null(client: AsyncClient, db_session: AsyncSession) -> None:
    await _open(client)
    r = await _post(client, type="report", tier_c=None)
    assert r.status_code == 201, r.text
    assert r.json()["msg"]["tier_c"] is None
    is_null = await db_session.scalar(
        text("SELECT tier_c IS NULL FROM messages WHERE msg_id = :m"),
        {"m": r.json()["msg"]["msg_id"]},
    )
    assert is_null is True


# --- T3 load (not A7) --------------------------------------------------------


async def test_large_values_are_not_refused_and_survive(client: AsyncClient) -> None:
    wide = WIDE_CHAR * (MIB // 4)
    assert len(wide.encode("utf-8")) == MIB
    value = {
        "v": 1,
        "labels": [wide],
        "ask": wide,
        "security_basis": {"mode": "widen", "text": wide},
    }
    await _open(client)
    payload = json.dumps(
        {"author": "alice", "content": wide, "type": "handoff", "tier_c": value},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    # Four 1 MiB strings plus the JSON around them.
    assert 4 * MIB < len(payload) < 4 * MIB + 1024
    r = await client.post(
        "/v1/projects/p/threads/T-1/messages",
        content=payload,
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 201, r.text[:500]
    assert _canon(r.json()["msg"]["tier_c"]) == _canon(value)
    last = (await _messages(client))[-1]
    assert last["content"] == wide
    assert _canon(last["tier_c"]) == _canon(value)


# --- T4 floor ----------------------------------------------------------------


@pytest.mark.parametrize("value", [[], "x"], ids=["array", "string"])
async def test_non_object_is_422_and_writes_nothing(client: AsyncClient, value: Any) -> None:
    await _open(client)
    before = len(await _messages(client))
    r = await _post(client, type="report", tier_c=value)
    assert r.status_code == 422, r.text
    assert len(await _messages(client)) == before


@pytest.mark.parametrize("value", [[], "x", 1], ids=["array", "string", "number"])
async def test_db_check_refuses_non_object(
    client: AsyncClient, db_session: AsyncSession, value: Any
) -> None:
    await _open(client)
    db_session.add(
        Message(
            project="p",
            msg_id="msg-900",
            thread_id="T-1",
            author="alice",
            timestamp=datetime.now(UTC),
            type="report",
            content="written around the API",
            tier_c=value,
        )
    )
    with pytest.raises(IntegrityError) as ei:
        await db_session.flush()
    assert "messages_tier_c_shape_check" in str(ei.value)


# --- T5 idempotency ----------------------------------------------------------


async def test_same_key_same_tier_c_is_replayed(client: AsyncClient) -> None:
    await _open(client)
    first = await _post(client, type="report", idempotency_key="k1", tier_c=TIER_C)
    assert first.status_code == 201, first.text
    again = await _post(client, type="report", idempotency_key="k1", tier_c=TIER_C)
    assert again.status_code == 201, again.text
    assert again.json()["replayed"] is True
    assert _canon(again.json()["msg"]["tier_c"]) == _canon(TIER_C)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"tier_c": TIER_C}, {"tier_c": {**TIER_C, "labels": ["cost"]}}),
        ({}, {"tier_c": None}),
        ({"tier_c": None}, {}),
    ],
    ids=["value-changed", "omitted-then-null", "null-then-omitted"],
)
async def test_same_key_different_tier_c_is_409_and_writes_nothing(
    client: AsyncClient, first: dict[str, Any], second: dict[str, Any]
) -> None:
    await _open(client)
    r = await _post(client, type="report", idempotency_key="k1", **first)
    assert r.status_code == 201, r.text
    before = len(await _messages(client))
    r = await _post(client, type="report", idempotency_key="k1", **second)
    assert r.status_code == 409, r.text
    assert len(await _messages(client)) == before


# --- keys are opaque too (PR #56 gate round 1, Obj-1) -------------------------

#: Distinct JSON keys that differ only in surrounding whitespace.
WS_KEYS: dict[str, Any] = {"ask": "first", " ask ": "second", "n": {" k ": 1, "k": 2}}


async def test_whitespace_distinct_keys_survive_post_and_get(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _open(client)
    r = await _post(client, type="report", tier_c=WS_KEYS)
    assert r.status_code == 201, r.text
    assert _canon(r.json()["msg"]["tier_c"]) == _canon(WS_KEYS)
    assert _canon((await _messages(client))[-1]["tier_c"]) == _canon(WS_KEYS)
    # `::text` + json.loads: a raw text() query has no JSONB result type, so
    # the driver's decoding of the column is not something to rely on here.
    stored = await db_session.scalar(
        text("SELECT tier_c::text FROM messages WHERE msg_id = :m"),
        {"m": r.json()["msg"]["msg_id"]},
    )
    assert _canon(json.loads(stored)) == _canon(WS_KEYS)


async def test_same_key_whitespace_distinct_tier_c_key_is_409(client: AsyncClient) -> None:
    await _open(client)
    r = await _post(client, type="report", idempotency_key="k1", tier_c={"ask": "x"})
    assert r.status_code == 201, r.text
    before = len(await _messages(client))
    r = await _post(client, type="report", idempotency_key="k1", tier_c={" ask ": "x"})
    assert r.status_code == 409, r.text
    assert len(await _messages(client)) == before
