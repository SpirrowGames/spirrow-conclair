"""Request / response of ``POST /v1/agent_sessions/{uuid}/operator_end``.

T-conclair-session-operator-end-without-claim-token v1 §1 (msg-166). The
route lives on the UDS principal app only. ``extra="forbid"`` and no
whitespace stripping, as on every UDS body: ``authenticated_principal`` is
checked raw by ``check_principal`` (422 ``PrincipalInvalid``), and
``relay_origin`` is refused (422 ``PrincipalFieldForbidden``).

``evidence`` is typed only as an object here. Its contract (the PR-B dry-run
JSON) is checked by ``services.operator_end.check_evidence`` *after* the
principal is authorised. The guarantee is narrower than "403 whatever it
sends": this model is validated before the handler runs, so a body that
fails it (``evidence`` not an object, a malformed ``ruling`` or
``claimed_os_user``) is a 422 for any caller. For a schema-valid body, a
principal not in the grants gets the 403 before any evidence check or DB
read. Host authorisation is different: it is checked against the locked row,
so a granted principal whose hosts exclude the row's host gets its 403 after
the row is read (still before any evidence check or write). Pinned by
``tests/integration/test_api_operator_end.py::test_authorisation_comes_before_the_row_lookup``
and ``::test_host_authorisation_follows_the_row_read_and_precedes_evidence``.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from spirrow_conclair.schemas.agent_session import BoardState
from spirrow_conclair.schemas.uds import _uds_before

#: ``<project>/msg-<n>``: the project shape of ``api.relay.IDENTIFIER_RE`` and
#: the stored msg_id form, compared verbatim (so ``msg-001`` stays ``msg-001``).
RULING_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,199})/(msg-[0-9]{1,18})", re.ASCII)
#: A user name as an OS reports it; ``\`` admits ``DOMAIN\user``. Recorded,
#: never used to authorise.
OS_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@\\-]{0,127}", re.ASCII)


class OperatorEndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authenticated_principal: str
    claimed_os_user: str = Field(min_length=1, max_length=128)
    ruling: str = Field(min_length=1, max_length=260)
    evidence: dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def _principal(cls, data: Any) -> Any:
        return _uds_before(data)

    @field_validator("claimed_os_user")
    @classmethod
    def _os_user(cls, value: str) -> str:
        if OS_USER_RE.fullmatch(value) is None:
            raise ValueError("claimed_os_user is not a user name")
        return value

    @field_validator("ruling")
    @classmethod
    def _ruling(cls, value: str) -> str:
        if RULING_RE.fullmatch(value) is None:
            raise ValueError("ruling must be '<project>/msg-<n>'")
        return value


class OperatorEndResponse(BaseModel):
    """``result=ended``: this call closed the row and wrote ``audit_id``.
    ``result=already_ended``: nothing was written; ``audit_id`` is the
    operator-end audit row if one exists, else ``null`` (v2 Obj-3, msg-168)."""

    result: Literal["ended", "already_ended"]
    cc_session_uuid: str
    audit_id: int | None
    board_state: BoardState
