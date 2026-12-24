"""Relay-open guards: ``ReservedTag`` and ``ForbiddenHandoff``.

spirrow-magickit/T-chatroom-relay-open-thread v2 (msg-2309), Conclair half on
spirrow-conclair/T-conclair-relay-open-thread:

* the ``relay-opened`` tag is server-only, so a client-built open or post that
  carries it is a 422 ``ReservedTag`` (v1 §1-3 / §4, kept by v2);
* a relay-opened thread never hands to Fermi, by the structured field or by a
  whole body line, case-insensitively (v2 Obj-1-3). The route wiring is in
  ``tests/integration/test_relay_open_guards.py``.
"""

# No `from __future__ import annotations`: the route below annotates its
# body with a runtime variable, which FastAPI must be able to resolve.

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.exceptions import ChatroomReservedTagError
from spirrow_conclair.schemas import OpenThreadRequest, PostMessageRequest
from spirrow_conclair.schemas.uds import UdsOpenThreadRequest, UdsPostMessageRequest
from spirrow_conclair.services.relay_open import forbidden_handoff_via

_OPEN = {"thread_id": "T-x", "title": "t", "owner": "Bohr", "propose_content": "p"}
_POST = {"type": "report", "author": "Bohr", "content": "x"}


def _client(model: type[BaseModel]) -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.post("/w")
    async def _w(body: model) -> dict[str, bool]:  # type: ignore[valid-type]
        return {"ok": True}

    return TestClient(app)


def _assert_reserved(resp: Any) -> None:
    assert resp.status_code == 422
    assert resp.json() == {
        "error_type": "ReservedTag",
        "error": resp.json()["error"],
        "details": {"tags": ["relay-opened"]},
    }


def test_tcp_open_with_relay_opened_tag_is_422_reserved_tag() -> None:
    client = _client(OpenThreadRequest)
    assert client.post("/w", json={**_OPEN, "tags": ["x"]}).status_code == 200
    _assert_reserved(client.post("/w", json={**_OPEN, "tags": ["x", "relay-opened"]}))
    # The models strip whitespace on their strings; the refusal does too.
    _assert_reserved(client.post("/w", json={**_OPEN, "tags": [" relay-opened "]}))


def test_tcp_post_with_relay_opened_tag_is_422_reserved_tag() -> None:
    client = _client(PostMessageRequest)
    assert client.post("/w", json={**_POST, "tags": ["x"]}).status_code == 200
    _assert_reserved(client.post("/w", json={**_POST, "tags": ["relay-opened"]}))


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (UdsOpenThreadRequest, {**_OPEN, "authenticated_principal": "tailnet:n"}),
        (UdsPostMessageRequest, {**_POST, "authenticated_principal": "tailnet:n"}),
    ],
    ids=["uds-open", "uds-post"],
)
def test_generic_uds_writes_refuse_the_tag_too(
    model: type[BaseModel], body: dict[str, Any]
) -> None:
    """Only the relay-open routes may set the tag; the generic UDS writes
    inherit the refusal from the TCP models."""
    with pytest.raises(ChatroomReservedTagError):
        model.model_validate({**body, "tags": ["relay-opened"]})


@pytest.mark.parametrize(
    ("next_participant", "content", "expected"),
    [
        (None, "body", None),
        ("Bohr", "NEXT: Bohr", None),
        ("Fermi", "body", "next_participant"),
        (" fermi ", "body", "next_participant"),
        ("FERMI", "body", "next_participant"),
        (None, "text\nNEXT: Fermi", "content"),
        (None, "text\nnext: fermi\n", "content"),
        (None, "NEXT:Fermi   \r\nmore", "content"),
        # Whole-line match only: a mention inside a line is not a handoff.
        (None, "do not write NEXT: Fermi here", None),
        (None, "NEXT: Fermitron", None),
        (None, "> NEXT: Fermi", None),
    ],
)
def test_forbidden_handoff_via(
    next_participant: str | None, content: str, expected: str | None
) -> None:
    assert forbidden_handoff_via(next_participant, content) == expected
