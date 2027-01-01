"""UDS request models: principal required and shape-checked, relay_origin refused."""

import pytest

from spirrow_conclair.exceptions import (
    ChatroomPrincipalFieldForbiddenError,
    ChatroomPrincipalInvalidError,
)
from spirrow_conclair.schemas.uds import (
    RelayRequest,
    UdsCloseThreadRequest,
    UdsOpenThreadRequest,
    UdsPostMessageRequest,
    check_principal,
)

GOOD = "google:someone@example.com"
_VALID = {
    UdsPostMessageRequest: {"type": "report", "author": "Bohr", "content": "x"},
    UdsOpenThreadRequest: {
        "thread_id": "T-x",
        "title": "t",
        "owner": "Bohr",
        "propose_content": "p",
    },
    UdsCloseThreadRequest: {"summary_content": "s", "author": "Bohr"},
    RelayRequest: {
        "head_msg_id": "msg-1",
        "persona": "Bohr",
        "target": "T-y",
        "content": "c",
    },
}
_MODELS = list(_VALID)


@pytest.mark.parametrize(
    "value",
    [GOOD, "tailnet:node-1", "google:" + "a" * 320],
)
def test_principal_shape_accepts(value: str) -> None:
    assert check_principal(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "google:",
        "github:x",
        "Google:x",
        "google:a b",
        "google:x\n",
        "google:x\r\n",
        "google:x\ny",
        "google:١",
        "google:" + "a" * 321,
        " google:x",
        123,
    ],
)
def test_principal_shape(value: object) -> None:
    with pytest.raises(ChatroomPrincipalInvalidError) as info:
        check_principal(value)
    assert info.value.error_type == "PrincipalInvalid"


@pytest.mark.parametrize("model", _MODELS, ids=lambda m: m.__name__)
def test_uds_models_accept_principal(model: type) -> None:
    parsed = model.model_validate({**_VALID[model], "authenticated_principal": GOOD})
    assert parsed.authenticated_principal == GOOD


#: The relay post is the one UDS body whose principal is optional (ruling
#: msg-365, X-5a); every other UDS body still requires it.
_PRINCIPAL_REQUIRED = [m for m in _MODELS if m is not RelayRequest]


@pytest.mark.parametrize("model", _PRINCIPAL_REQUIRED, ids=lambda m: m.__name__)
def test_uds_models_require_principal(model: type) -> None:
    with pytest.raises(ChatroomPrincipalInvalidError):
        model.model_validate(_VALID[model])


def test_relay_request_principal_optional() -> None:
    parsed = RelayRequest.model_validate(_VALID[RelayRequest])
    assert parsed.authenticated_principal is None
    parsed = RelayRequest.model_validate(
        {**_VALID[RelayRequest], "authenticated_principal": None}
    )
    assert parsed.authenticated_principal is None


@pytest.mark.parametrize("value", ["", "github:x", "google:x\n", 123])
def test_relay_request_refuses_malformed_principal(value: object) -> None:
    with pytest.raises(ChatroomPrincipalInvalidError):
        RelayRequest.model_validate(
            {**_VALID[RelayRequest], "authenticated_principal": value}
        )


def test_relay_request_refuses_relay_origin_without_principal() -> None:
    with pytest.raises(ChatroomPrincipalFieldForbiddenError):
        RelayRequest.model_validate({**_VALID[RelayRequest], "relay_origin": {}})


@pytest.mark.parametrize("model", _MODELS, ids=lambda m: m.__name__)
def test_uds_models_refuse_client_relay_origin(model: type) -> None:
    with pytest.raises(ChatroomPrincipalFieldForbiddenError) as info:
        model.model_validate(
            {**_VALID[model], "authenticated_principal": GOOD, "relay_origin": {}}
        )
    assert info.value.details == {"fields": ["relay_origin"]}


def test_relay_request_does_not_strip_whitespace() -> None:
    """A trailing newline must survive to the identifier check (msg-027 §0.2)."""
    parsed = RelayRequest.model_validate(
        {**_VALID[RelayRequest], "target": "T-y\n", "authenticated_principal": GOOD}
    )
    assert parsed.target == "T-y\n"


def test_relay_request_forbids_extra_keys() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RelayRequest.model_validate(
            {**_VALID[RelayRequest], "authenticated_principal": GOOD, "role": "proposer"}
        )
