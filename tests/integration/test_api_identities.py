"""PUT/GET /v1/identities and the warn-period identity counters.

T-identity-required-and-auto-read-cursor v2 §1-§2 (msg-064), v3 §1 / §5
(msg-066), v4 §1 / §5 (msg-068).
"""

from __future__ import annotations

import asyncio

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _put(client: AsyncClient, generation: object, names: object) -> tuple[int, dict]:
    r = await client.put("/v1/identities", json={"generation": generation, "names": names})
    return r.status_code, r.json()


async def _registry(client: AsyncClient) -> dict:
    r = await client.get("/v1/identities")
    assert r.status_code == 200, r.text
    return r.json()


async def _warnings(client: AsyncClient, **params: str) -> dict:
    r = await client.get("/v1/identity-warnings", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _counts(body: dict) -> dict[tuple[str, str, str], int]:
    return {(i["route"], i["reason"], i["identity"]): i["count"] for i in body["items"]}


async def _open(client: AsyncClient, owner: str = "Bohr") -> None:
    r = await client.post(
        "/v1/projects/p/threads",
        json={"thread_id": "T-1", "title": "t", "owner": owner, "propose_content": "x"},
    )
    assert r.status_code == 201, r.text


# --- registry: first sync (v4 §1, msg-067 Obj-3-1) ----------------------


async def test_unsynced_registry_reads_null_generation(client: AsyncClient) -> None:
    reg = await _registry(client)
    assert reg == {"generation": None, "names_sha256": None, "synced_at": None, "names": []}


async def test_first_put_after_migration_is_applied(client: AsyncClient) -> None:
    code, body = await _put(client, 1, ["Bohr", "Einstein", "Fermi"])
    assert code == 200, body
    assert body == {"applied": True, "generation": 1, "count": 3}
    reg = await _registry(client)
    assert reg["generation"] == 1
    assert reg["names"] == ["Bohr", "Einstein", "Fermi"]
    assert reg["names_sha256"] and reg["synced_at"]


async def test_resend_of_same_generation_and_list_changes_nothing(
    client: AsyncClient,
) -> None:
    await _put(client, 1, ["Bohr", "Fermi"])
    before = await _registry(client)
    # Same set, other order and a repeat: still the same list.
    code, body = await _put(client, 1, ["Fermi", "Bohr", "Bohr"])
    assert code == 200, body
    assert body == {"applied": False, "generation": 1, "count": 2}
    assert await _registry(client) == before


async def test_same_generation_with_other_names_is_409(client: AsyncClient) -> None:
    await _put(client, 3, ["Bohr", "Fermi"])
    code, body = await _put(client, 3, ["Bohr"])
    assert code == 409, body
    assert body["error_type"] == "RegistryGenerationConflict"
    assert body["details"] == {"generation": 3, "stored_generation": 3}
    assert (await _registry(client))["names"] == ["Bohr", "Fermi"]


async def test_older_generation_is_not_applied(client: AsyncClient) -> None:
    await _put(client, 5, ["Bohr", "Fermi"])
    code, body = await _put(client, 4, ["Bohr", "Fermi", "Deleted"])
    assert code == 200, body
    assert body == {"applied": False, "generation": 5, "count": 2}
    assert (await _registry(client))["names"] == ["Bohr", "Fermi"]


async def test_newer_generation_replaces_the_whole_set(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr", "Fermi"])
    code, body = await _put(client, 2, ["Bohr", "Heisenberg"])
    assert code == 200, body
    assert body == {"applied": True, "generation": 2, "count": 2}
    assert (await _registry(client))["names"] == ["Bohr", "Heisenberg"]


# --- registry: request refusals (422) -----------------------------------


async def test_empty_names_is_422_and_keeps_the_copy(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    code, body = await _put(client, 2, [])
    assert code == 422, body
    reg = await _registry(client)
    assert reg["generation"] == 1 and reg["names"] == ["Bohr"]


async def test_bad_generation_is_422(client: AsyncClient) -> None:
    for generation in (0, -1, "1", 1.5, True, None):
        code, body = await _put(client, generation, ["Bohr"])
        assert code == 422, (generation, body)
    assert (await _registry(client))["generation"] is None


async def test_generation_at_bigint_max_is_stored_and_one_more_is_422(
    client: AsyncClient,
) -> None:
    code, body = await _put(client, 9223372036854775807, ["Bohr"])
    assert code == 200, body
    assert body["generation"] == 9223372036854775807
    code, body = await _put(client, 9223372036854775808, ["Bohr", "Fermi"])
    assert code == 422, body
    reg = await _registry(client)
    assert reg["generation"] == 9223372036854775807
    assert reg["names"] == ["Bohr"]


async def test_get_reads_meta_and_names_from_one_statement(
    client: AsyncClient, monkeypatch
) -> None:
    """GET must not pair one generation with another generation's names.

    Counts the statements GET sends: one statement is one READ COMMITTED
    snapshot, so a PUT committing mid-request cannot split meta from names.
    """
    from sqlalchemy import event

    from spirrow_conclair import db as app_db

    await _put(client, 1, ["Bohr", "Fermi"])
    captured: list[object] = []

    def _capture(conn, clauseelement, multiparams, params, execution_options):  # type: ignore[no-untyped-def]
        captured.append(clauseelement)

    assert app_db._engine is not None
    event.listen(app_db._engine.sync_engine, "before_execute", _capture)
    try:
        reg = await _registry(client)
    finally:
        event.remove(app_db._engine.sync_engine, "before_execute", _capture)
    assert len(captured) == 1, captured
    assert reg["generation"] == 1
    assert reg["names"] == ["Bohr", "Fermi"]


async def test_invalid_name_is_422_with_positions(client: AsyncClient) -> None:
    code, body = await _put(client, 1, ["Bohr", "has space", "ok", "line\nbreak", ""])
    assert code == 422, body
    assert body["error_type"] == "IdentityNameInvalid"
    assert body["details"] == {"indexes": [1, 3, 4]}
    assert (await _registry(client))["generation"] is None


# --- registry: concurrency and the singleton row ------------------------


async def test_concurrent_first_puts_leave_the_larger_generation(
    client: AsyncClient,
) -> None:
    results = await asyncio.gather(
        _put(client, 7, ["Bohr", "Seven"]),
        _put(client, 9, ["Bohr", "Nine"]),
    )
    assert all(code == 200 for code, _ in results), results
    reg = await _registry(client)
    assert reg["generation"] == 9
    assert reg["names"] == ["Bohr", "Nine"]
    # Generation 9 is applied whichever request took the lock first; 7 is
    # applied only if it went first.
    applied = {body["generation"] for _, body in results if body["applied"]}
    assert 9 in applied


async def test_missing_meta_row_is_500_and_not_recreated(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as s:
        await s.execute(text("DELETE FROM chatroom_identity_registry_meta"))
        await s.commit()
    code, body = await _put(client, 1, ["Bohr"])
    assert code == 500, body
    assert body["error_type"] == "RegistryMetaMissing"
    async with session_factory() as s:
        n = await s.scalar(text("SELECT count(*) FROM chatroom_identity_registry_meta"))
        names = await s.scalar(text("SELECT count(*) FROM chatroom_identities"))
    assert n == 0
    assert names == 0


async def test_meta_is_a_singleton(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as s:
        try:
            await s.execute(
                text("INSERT INTO chatroom_identity_registry_meta (id) VALUES (2)")
            )
        except Exception as exc:  # IntegrityError from the CHECK
            assert "chatroom_identity_registry_meta_singleton" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("a second meta row was accepted")


# --- warn period: counting (v2 §2) --------------------------------------


async def test_reads_without_identity_count_missing_and_pass(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    await _open(client)
    assert (await client.get("/v1/projects/p/threads")).status_code == 200
    assert (await client.get("/v1/projects/p/threads/T-1")).status_code == 200
    assert (await client.get("/v1/projects/p/events")).status_code == 200
    assert (await client.get("/v1/projects/p/threads/T-1/digest")).status_code == 200
    counts = _counts(await _warnings(client))
    assert counts == {
        ("list_threads", "missing", ""): 1,
        ("get_thread", "missing", ""): 1,
        ("events", "missing", ""): 1,
        ("digest_get", "missing", ""): 1,
    }


async def test_registered_identity_is_not_counted(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    await _open(client, owner="Bohr")
    params = {"identity_name": "Bohr"}
    await client.get("/v1/projects/p/threads", params=params)
    await client.get("/v1/projects/p/threads/T-1", params=params)
    await client.get("/v1/projects/p/unread", params=params)
    r = await client.post(
        "/v1/projects/p/threads/T-1/messages",
        json={"type": "report", "author": "Bohr", "content": "r"},
    )
    assert r.status_code == 201, r.text
    r = await client.post("/v1/projects/p/threads/T-1/read", json={"identity_name": "Bohr"})
    assert r.status_code == 200, r.text
    assert (await _warnings(client))["items"] == []


async def test_unknown_identity_is_counted_exactly(client: AsyncClient) -> None:
    """Exact match, no normalisation: ``bohr`` is not ``Bohr`` (v2 §1)."""
    await _put(client, 1, ["Bohr"])
    await _open(client, owner="bohr")
    await client.get("/v1/projects/p/threads/T-1", params={"identity_name": "bohr"})
    await client.get("/v1/projects/p/threads/T-1", params={"identity_name": "bohr"})
    counts = _counts(await _warnings(client))
    assert counts == {
        ("open_thread", "unknown", "bohr"): 1,
        ("get_thread", "unknown", "bohr"): 2,
    }


async def test_before_first_sync_every_name_is_unknown(client: AsyncClient) -> None:
    await _open(client, owner="Bohr")
    counts = _counts(await _warnings(client))
    assert counts == {("open_thread", "unknown", "Bohr"): 1}


async def test_write_routes_count_their_author(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    await _open(client, owner="Bohr")
    r = await client.post(
        "/v1/projects/p/threads/T-1/messages",
        json={"type": "report", "author": "Ghost", "content": "r"},
    )
    assert r.status_code == 201, r.text
    r = await client.put(
        "/v1/projects/p/threads/T-1/digest",
        json={
            "scope": "thread",
            "style": "short",
            "digest": "d",
            "source_last_msg_id": "msg-002",
            "source_msg_count": 2,
            "producer": "Digester",
        },
    )
    assert r.status_code in (200, 201), r.text
    r = await client.post("/v1/projects/p/threads/T-1/read", json={"identity_name": "Reader"})
    assert r.status_code == 200, r.text
    r = await client.post(
        "/v1/projects/p/threads/T-1/close",
        json={"author": "Bohr", "summary_content": "done"},
    )
    assert r.status_code == 201, r.text
    counts = _counts(await _warnings(client))
    assert counts == {
        ("post_message", "unknown", "Ghost"): 1,
        ("digest_put", "unknown", "Digester"): 1,
        ("mark_read", "unknown", "Reader"): 1,
    }


async def test_warning_counted_even_when_route_refuses(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    r = await client.post(
        "/v1/projects/p/threads/T-missing/messages",
        json={"type": "report", "author": "Ghost", "content": "r"},
    )
    assert r.status_code == 404, r.text
    r = await client.get("/v1/projects/p/threads/T-missing")
    assert r.status_code == 404, r.text
    counts = _counts(await _warnings(client))
    assert counts == {
        ("post_message", "unknown", "Ghost"): 1,
        ("get_thread", "missing", ""): 1,
    }


async def test_empty_identity_name_counts_as_missing(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    await _open(client)
    r = await client.get("/v1/projects/p/threads", params={"identity_name": ""})
    assert r.status_code == 200, r.text
    assert _counts(await _warnings(client)) == {("list_threads", "missing", ""): 1}


async def test_ui_reads_are_not_counted_under_api_routes(client: AsyncClient) -> None:
    """The UI calls the API handlers as functions; ``via_http`` is False there.

    UI reads are counted under their own ``ui:`` routes (PR3), never under the
    API's; per-entry coverage is in ``test_ui_identity.py``.
    """
    await _put(client, 1, ["Bohr"])
    await _open(client)
    r = await client.get("/ui/projects/p/threads/T-1")
    assert r.status_code == 200, r.text
    r = await client.get("/ui/projects/p/threads")
    assert r.status_code == 200, r.text
    assert _counts(await _warnings(client)) == {
        ("ui:get_thread", "missing", ""): 1,
        ("ui:list_threads", "missing", ""): 1,
    }


async def test_warnings_filter_by_route(client: AsyncClient) -> None:
    await _put(client, 1, ["Bohr"])
    await _open(client)
    await client.get("/v1/projects/p/threads")
    await client.get("/v1/projects/p/threads/T-1")
    body = await _warnings(client, route="get_thread")
    assert _counts(body) == {("get_thread", "missing", ""): 1}
    assert body["total_count"] == 1
