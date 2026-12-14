"""The replay contract fixture: what a keyed close records, as Conclair answers it.

Thread: spirrow-conclair/T-conclair-replay-contract-fixture (design msg-099,
revised msg-101 / msg-103, go msg-104). Consumer: Magickit's close-authority
golden test, which used to carry a hand-written copy of Conclair's recording
rule (``_conclair_records`` in magickit ``tests/unit/test_close_authority.py``).
It is to read ``contracts/replay_check_close_records.v1.json`` instead
(tracking thread: spirrow-magickit/T-magickit-adopt-replay-contract-fixture).

How the rows are made, and why none of them is computed here:

* Every row comes from a keyed close sent through ``POST .../messages`` and the
  ``POST .../messages/replay-check`` answer for the same key. This file holds
  no copy of the rule "when is ``owner_override`` / a sanction recorded": the
  ``replay`` and ``refused`` values are copied from the HTTP responses.
* The cases are the full product of the axes, in a fixed order (no sort):
  ``owner_relation`` ``author`` -> ``other``, ``owner_override`` ``false`` ->
  ``true``, ``sanction_kind`` ``null`` first and then the vocabulary in sorted
  order. The kinds are read from ``CloseSanctionKind`` at run time, so a kind
  added to the vocabulary adds rows and fails this test until the fixture is
  regenerated.
* Each case gets its own thread, its own idempotency key and, where the kind
  needs evidence, an evidence msg posted in that thread. No case depends on
  another.
* Before the post, the thread row is read back from the DB and the case's
  ``owner_relation`` is asserted against the stored owner and the author about
  to post. A setup mistake therefore fails the test instead of becoming a
  contract row.
* ``stored`` requires a 201 and a replay-check ``match`` whose ``author`` and
  ``closes_thread`` are the ones posted. ``refused`` is accepted only for a
  refusal listed in ``ALLOWED_REFUSALS``, and only when its ``details`` name
  this case's thread, its stored owner and its author, and replay-check
  must then answer ``absent``. Any other outcome (another status, a 422 from
  missing evidence, an ``absent`` replay after a 201, a ``match`` after a
  refusal) fails the test, in regeneration too.

``owner_relation=none`` (an owner-less thread) is in the design but cannot be
built: ``threads.owner`` is NOT NULL (``alembic/versions/0001_initial.py:38``).
``test_threads_owner_is_not_nullable`` pins that. If it ever fails, the
``none`` relation needs all three of: an entry in ``OWNER_RELATIONS``, an
owner-less setup path in ``_run_case`` (every thread is opened with owner
``OWNER`` today) and a branch in ``_assert_relation``.

Running:

* Normal run: the committed file's text must equal the generated text
  exactly, or the test fails and prints the generated document. Text, not
  parsed JSON: Python's ``==`` would take a committed ``0`` for a generated
  ``false``, and the consumer reads the file's JSON types.
* ``CONCLAIR_WRITE_CONTRACT_FIXTURE=1``: write the generated document to the
  file instead (the per-case checks above still apply).

What CI guarantees is only that Conclair's real path and *this repository's*
fixture agree. A Magickit copy that was not re-imported after a change here
stays green in both repositories; that is an operational risk, handled by the
``contracts/`` rule in ``CLAUDE.md``, not by CI.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, get_args

from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from spirrow_conclair.models import Thread
from spirrow_conclair.schemas.close_sanction_vocab import CloseSanctionKind

P = "p"
SCHEMA = "replay_check_close_records/v1"
FIXTURE_PATH = (
    Path(__file__).resolve().parents[2] / "contracts" / "replay_check_close_records.v1.json"
)
WRITE_ENV = "CONCLAIR_WRITE_CONTRACT_FIXTURE"

OWNER = "owner-ident"
OTHER_AUTHOR = "closer-ident"

OWNER_RELATIONS: tuple[str, ...] = ("author", "other")
OWNER_OVERRIDES: tuple[bool, ...] = (False, True)

#: The refusals a contract row may record: (HTTP status, ``error_type``, the
#: key set of ``details``). Anything else is a failed test, never a row. The
#: owner refusal is a generic ``ChatroomIntegrityError``
#: (``services/integrity.py`` ``assert_closes_thread_rule``), so the code
#: alone would not tell it from a type or thread mismatch; the details keys do.
ALLOWED_REFUSALS: frozenset[tuple[int, str, frozenset[str]]] = frozenset(
    {
        (409, "ChatroomIntegrityError", frozenset({"thread_id", "thread_owner", "author"})),
    }
)


def _sanction_kinds() -> list[str | None]:
    kinds: list[str | None] = [None]
    kinds.extend(sorted(get_args(CloseSanctionKind)))
    return kinds


def _cases() -> list[dict[str, Any]]:
    return [
        {"owner_relation": relation, "owner_override": override, "sanction_kind": kind}
        for relation in OWNER_RELATIONS
        for override in OWNER_OVERRIDES
        for kind in _sanction_kinds()
    ]


def _thread_id(case: dict[str, Any]) -> str:
    override = "ovr" if case["owner_override"] else "noovr"
    return f"T-{case['owner_relation']}-{override}-{case['sanction_kind'] or 'null'}"


async def _ok(r: Any) -> dict[str, Any]:
    assert r.status_code == 201, r.text
    body: dict[str, Any] = r.json()
    return body


async def _evidence_and_sanction(
    client: AsyncClient, thread_id: str, kind: str | None
) -> dict[str, Any] | None:
    """The sanction object for ``kind``, posting its evidence msg first.

    The evidence msg is the last post before the close, so a
    ``settled_disposition`` head is still the head when the close arrives.
    """
    url = f"/v1/projects/{P}/threads/{thread_id}/messages"
    if kind is None:
        return None
    if kind == "human_override":
        return {"kind": kind, "reason": "contract fixture"}
    if kind == "pr_gate_ledger":
        return {
            "kind": kind,
            "pr": "SpirrowGames/spirrow-conclair#1",
            "merged_head": "0000000",
            "approving_review_id": "PRR_contract_fixture",
        }
    if kind == "naysayer_approved":
        body = await _ok(
            await client.post(
                url,
                json={
                    "type": "report",
                    "author": "Einstein",
                    "role": "naysayer",
                    "content": "APPROVE",
                },
            )
        )
        return {"kind": kind, "review_msg_id": body["msg"]["msg_id"]}
    if kind == "settled_disposition":
        body = await _ok(
            await client.post(
                url,
                json={
                    "type": "report",
                    "author": "Bohr",
                    "role": "proposer",
                    "content": "settled",
                    "disposition": {"kind": "done"},
                },
            )
        )
        return {"kind": kind, "head_msg_id": body["msg"]["msg_id"]}
    if kind == "unspecified":
        return {"kind": kind}
    raise AssertionError(
        f"close_sanction kind {kind!r} has no evidence builder in this test: add one, "
        f"then regenerate the fixture with {WRITE_ENV}=1"
    )


async def _stored_owner(sf: async_sessionmaker[AsyncSession], thread_id: str) -> str | None:
    async with sf() as s:
        owner: str | None = (
            await s.execute(
                select(Thread.owner).where(Thread.project == P, Thread.thread_id == thread_id)
            )
        ).scalar_one()
        return owner


def _assert_relation(case: dict[str, Any], owner: str | None, author: str) -> None:
    relation = case["owner_relation"]
    if relation == "author":
        ok = owner == author
    elif relation == "other":
        ok = owner is not None and owner != author
    else:
        raise AssertionError(f"unknown owner_relation {relation!r}")
    assert ok, (
        f"setup error, not a contract row: case {case} has stored owner {owner!r} "
        f"and author {author!r}"
    )


async def _run_case(
    client: AsyncClient, sf: async_sessionmaker[AsyncSession], case: dict[str, Any]
) -> dict[str, Any]:
    thread_id = _thread_id(case)
    author = OWNER if case["owner_relation"] == "author" else OTHER_AUTHOR
    await _ok(
        await client.post(
            f"/v1/projects/{P}/threads",
            json={"thread_id": thread_id, "title": "t", "owner": OWNER, "propose_content": "start"},
        )
    )
    sanction = await _evidence_and_sanction(client, thread_id, case["sanction_kind"])

    owner = await _stored_owner(sf, thread_id)
    _assert_relation(case, owner, author)

    key = f"close-{thread_id}"
    content = "contract fixture close"
    request: dict[str, Any] = {
        "author": author,
        "msg_type": "decide",
        "content": content,
        "closes_thread": thread_id,
        "next_participant": None,
        "owner_override": case["owner_override"],
        "close_sanction": sanction,
    }
    body: dict[str, Any] = {
        "type": "decide",
        "author": author,
        "content": content,
        "closes_thread": thread_id,
        "owner_override": case["owner_override"],
        "idempotency_key": key,
        "idempotency_request": request,
    }
    if sanction is not None:
        body["close_sanction"] = sanction
    r = await client.post(f"/v1/projects/{P}/threads/{thread_id}/messages", json=body)

    check = await client.post(
        f"/v1/projects/{P}/threads/{thread_id}/messages/replay-check",
        json={"idempotency_key": key, "idempotency_request": request},
    )
    assert check.status_code == 200, f"case {case}: replay-check {check.status_code} {check.text}"
    answer = check.json()

    if r.status_code == 201:
        posted = r.json()
        assert posted["replayed"] is False, f"case {case}: {r.text}"
        assert "match" in answer, f"case {case}: stored post but replay-check said {answer}"
        match = answer["match"]
        assert match["msg_id"] == posted["msg"]["msg_id"], f"case {case}: {answer}"
        assert match["author"] == author, f"case {case}: {answer}"
        assert match["closes_thread"] == thread_id, f"case {case}: {answer}"
        return {
            "case": case,
            "outcome": "stored",
            "refused": None,
            "replay": {
                "owner_override": match["owner_override"],
                "close_sanction_kind": match["close_sanction_kind"],
            },
        }

    err = r.json()
    details = err.get("details") or {}
    shape = (r.status_code, err.get("error_type"), frozenset(details))
    assert shape in ALLOWED_REFUSALS, (
        f"case {case}: refusal {shape} is not a contract refusal: {r.text}"
    )
    assert details == {"thread_id": thread_id, "thread_owner": owner, "author": author}, (
        f"case {case}: refusal names another target: {r.text}"
    )
    # `is True`, not only `==`: dict equality would accept {"absent": 1}.
    assert answer == {"absent": True} and answer["absent"] is True, (
        f"case {case}: refused post but replay-check said {answer}"
    )
    return {
        "case": case,
        "outcome": "refused",
        "refused": {"status": r.status_code, "error": err["error_type"]},
        "replay": None,
    }


def _render(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


async def test_replay_contract_fixture_matches_the_real_path(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    rows = [await _run_case(client, session_factory, case) for case in _cases()]
    generated = _render({"schema": SCHEMA, "cases": rows})

    if os.environ.get(WRITE_ENV) == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(generated, encoding="utf-8", newline="\n")
        return

    assert FIXTURE_PATH.exists(), (
        f"{FIXTURE_PATH} is missing; regenerate with {WRITE_ENV}=1. Generated:\n{generated}"
    )
    # Exact text: parsed-JSON equality would accept 0 for false and 1 for true.
    committed = FIXTURE_PATH.read_text(encoding="utf-8")
    assert committed == generated, (
        f"{FIXTURE_PATH.name} no longer matches what Conclair records. If the change is "
        f"intended, regenerate with {WRITE_ENV}=1 and open the Magickit import follow-up "
        f"(CLAUDE.md, contracts/). Generated:\n{generated}"
    )


async def test_threads_owner_is_not_nullable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Why ``OWNER_RELATIONS`` has no ``none``: no thread can lack an owner.

    If this fails, owner-less threads became possible, and the fixture must
    gain the ``none`` relation (see the module docstring for the three places).
    """
    async with session_factory() as s:
        nullable = (
            await s.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'threads' AND column_name = 'owner'"
                )
            )
        ).scalar_one()
    assert nullable == "NO"
