"""Request / response models of the UDS principal app.

T-conclair-relay-principal-surface v1 §2 / §4 (msg-027), v2 (msg-029).

Every UDS write carries ``authenticated_principal`` -- required, checked by
``check_principal`` on the *raw* value before any whitespace stripping, so a
trailing ``\\n`` is refused rather than silently removed. ``relay_origin`` is
refused on this surface too: only the server builds it.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from spirrow_conclair.exceptions import (
    ChatroomPrincipalFieldForbiddenError,
    ChatroomPrincipalInvalidError,
)
from spirrow_conclair.schemas.message import CloseThreadRequest, PostMessageRequest
from spirrow_conclair.schemas.thread import OpenThreadRequest

#: ``google:<email>`` / ``tailnet:<node>``; printable ASCII, no space.
#: Matched with ``fullmatch`` -- ``$`` would accept a trailing ``\n``.
PRINCIPAL_RE = re.compile(r"(google|tailnet):[\x21-\x7e]{1,320}", re.ASCII)


def check_principal(value: Any) -> str:
    """Return ``value`` if it is a well-formed principal, else raise 422.

    CR / LF are refused explicitly as well as by the pattern, so the refusal
    does not depend on the character class staying narrow. Pinned by
    ``tests/unit/test_uds_models.py::test_principal_shape``.
    """
    if (
        not isinstance(value, str)
        or "\r" in value
        or "\n" in value
        or PRINCIPAL_RE.fullmatch(value) is None
    ):
        raise ChatroomPrincipalInvalidError(
            "authenticated_principal is required on this surface and must be "
            "'google:<id>' or 'tailnet:<id>' (printable ASCII, 1-320 chars)",
            details={"field": "authenticated_principal"},
        )
    return value


def _uds_before(data: Any) -> Any:
    if isinstance(data, dict):
        if "relay_origin" in data:
            raise ChatroomPrincipalFieldForbiddenError(
                "relay_origin is built by the server and cannot be sent",
                details={"fields": ["relay_origin"]},
            )
        check_principal(data.get("authenticated_principal"))
    return data


# The subclasses below override the parent's ``_refuse_principal_fields``
# by name: pydantic collects validators per name, so the TCP refusal of
# ``authenticated_principal`` is replaced, not stacked
# (tests/unit/test_uds_models.py::test_uds_models_accept_principal).


class UdsOpenThreadRequest(OpenThreadRequest):
    authenticated_principal: str

    @model_validator(mode="before")
    @classmethod
    def _refuse_principal_fields(cls, data: Any) -> Any:
        return _uds_before(data)


class UdsPostMessageRequest(PostMessageRequest):
    authenticated_principal: str

    @model_validator(mode="before")
    @classmethod
    def _refuse_principal_fields(cls, data: Any) -> Any:
        return _uds_before(data)


class UdsCloseThreadRequest(CloseThreadRequest):
    authenticated_principal: str

    @model_validator(mode="before")
    @classmethod
    def _refuse_principal_fields(cls, data: Any) -> Any:
        return _uds_before(data)


class RelayRequest(BaseModel):
    """``POST .../threads/{origin}/relay`` body (msg-027 §4).

    ``extra="forbid"`` and **no** ``str_strip_whitespace``: stripping would
    turn ``"T-x\\n"`` into ``"T-x"`` before the identifier check could refuse
    it (msg-027 §0.2). Identifier shapes are checked in the route, together
    with the path parameters, so all five go through one function.
    """

    model_config = ConfigDict(extra="forbid")

    head_msg_id: str
    persona: str
    target: str
    content: str = Field(min_length=1)
    #: Optional on the relay post only (ruling msg-365, X-5a): absent means
    #: the caller is unauthenticated and the row stores NULL. A value that
    #: is sent must still be well-formed. Every other UDS route keeps it
    #: required (``_uds_before``).
    authenticated_principal: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _principal(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "relay_origin" in data:
                raise ChatroomPrincipalFieldForbiddenError(
                    "relay_origin is built by the server and cannot be sent",
                    details={"fields": ["relay_origin"]},
                )
            if data.get("authenticated_principal") is not None:
                check_principal(data["authenticated_principal"])
        return data


class RelayResponse(BaseModel):
    msg_id: str
    target: str
    relay_origin: dict[str, Any]


class RelayOpenRequest(BaseModel):
    """``POST .../threads/{origin}/relay-open`` body (stage 1).

    spirrow-magickit/T-chatroom-relay-open-thread v1 §1 as kept by v2
    (msg-2309). Same model config as ``RelayRequest``: ``extra="forbid"`` and
    no whitespace stripping, so identifiers reach the shape check unchanged.
    ``project`` is accepted on purpose so a cross-project open is refused
    with ``RelayOpenCrossProject`` rather than silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    head_msg_id: str
    persona: str
    project: str
    thread_id: str
    title: str
    content: str = Field(min_length=1)
    authenticated_principal: str

    @model_validator(mode="before")
    @classmethod
    def _principal(cls, data: Any) -> Any:
        return _uds_before(data)


class RelayOpenResponse(BaseModel):
    project: str
    thread_id: str
    msg_id: str
    report_msg_id: str
    relay_origin: dict[str, Any]


class RelayOpenDecisionRequest(BaseModel):
    """Stage-2 approve / reject body (v1 §2 as revised by v2 Obj-1-2 / Obj-1-4).

    ``authenticated_principal`` must be a ``tailnet:`` principal (the human
    who pressed the button, as Magickit authenticated them). The origin and
    request are named in full -- (origin_project, origin_thread,
    request_msg_id) is the request key (v2 Obj-1-1).
    """

    model_config = ConfigDict(extra="forbid")

    origin_project: str
    origin_thread: str
    request_msg_id: str
    request_sha256: str
    authenticated_principal: str

    @model_validator(mode="before")
    @classmethod
    def _principal(cls, data: Any) -> Any:
        return _uds_before(data)


class RelayOpenDecisionResponse(BaseModel):
    decision: str
    report_msg_id: str
    project: str | None = None
    thread_id: str | None = None
    msg_id: str | None = None
