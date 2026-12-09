"""TCP write models refuse ``authenticated_principal`` / ``relay_origin``.

T-conclair-relay-principal-surface v1 §3 (msg-027): only the UDS principal
app records a principal, and only the server builds ``relay_origin``. On the
TCP surface both keys are a 422 ``PrincipalFieldForbidden``; every other
unknown key keeps being ignored, so Magickit's extra fields do not break.
"""

# No `from __future__ import annotations`: the route below annotates its
# body with a runtime variable, which FastAPI must be able to resolve.

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.exceptions import ChatroomPrincipalFieldForbiddenError
from spirrow_conclair.schemas import (
    CloseThreadRequest,
    OpenThreadRequest,
    PostMessageRequest,
)

_VALID: dict[type[BaseModel], dict[str, Any]] = {
    PostMessageRequest: {"type": "report", "author": "Bohr", "content": "x"},
    OpenThreadRequest: {
        "thread_id": "T-x",
        "title": "t",
        "owner": "Bohr",
        "propose_content": "p",
    },
    CloseThreadRequest: {"summary_content": "s", "author": "Bohr"},
}

_MODELS = list(_VALID)


@pytest.mark.parametrize("model", _MODELS, ids=lambda m: m.__name__)
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"authenticated_principal": "google:a@example.com"}, ["authenticated_principal"]),
        ({"relay_origin": {"kind": "post"}}, ["relay_origin"]),
        # null is still "the key was sent": refused, not read as "absent".
        ({"authenticated_principal": None}, ["authenticated_principal"]),
        (
            {"relay_origin": None, "authenticated_principal": "tailnet:n"},
            ["authenticated_principal", "relay_origin"],
        ),
    ],
)
def test_model_refuses_principal_keys(
    model: type[BaseModel], extra: dict[str, Any], expected: list[str]
) -> None:
    with pytest.raises(ChatroomPrincipalFieldForbiddenError) as info:
        model.model_validate({**_VALID[model], **extra})
    assert info.value.error_type == "PrincipalFieldForbidden"
    assert info.value.details == {"fields": expected}


@pytest.mark.parametrize("model", _MODELS, ids=lambda m: m.__name__)
def test_other_unknown_keys_are_still_ignored(model: type[BaseModel]) -> None:
    parsed = model.model_validate({**_VALID[model], "some_future_field": 1})
    assert not hasattr(parsed, "some_future_field")


@pytest.mark.parametrize("model", _MODELS, ids=lambda m: m.__name__)
def test_tcp_route_answers_422_principal_field_forbidden(
    model: type[BaseModel],
) -> None:
    """Through FastAPI's body validation and the registered handlers.

    The validator raises a non-``ValueError`` on purpose so the specific
    ``error_type`` survives instead of being folded into ``ValidationError``;
    this is the test that shows it reaches the wire that way.
    """
    app = FastAPI()
    register_error_handlers(app)

    @app.post("/w")
    async def _w(body: model) -> dict[str, bool]:  # type: ignore[valid-type]
        return {"ok": True}

    client = TestClient(app)
    ok = client.post("/w", json=_VALID[model])
    assert ok.status_code == 200

    refused = client.post(
        "/w", json={**_VALID[model], "authenticated_principal": "google:a@example.com"}
    )
    assert refused.status_code == 422
    assert refused.json() == {
        "error_type": "PrincipalFieldForbidden",
        "error": refused.json()["error"],
        "details": {"fields": ["authenticated_principal"]},
    }
