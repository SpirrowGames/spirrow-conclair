"""Principal-field refusal shared by every TCP write model.

T-conclair-relay-principal-surface v1 §3 (msg-027).
"""

from __future__ import annotations

from typing import Any

from spirrow_conclair.exceptions import ChatroomPrincipalFieldForbiddenError

#: Keys only the UDS principal app may carry (``authenticated_principal``) or
#: only the server may build (``relay_origin``). Every TCP write model
#: refuses them with ``refuse_principal_fields``.
PRINCIPAL_FIELDS: tuple[str, ...] = ("authenticated_principal", "relay_origin")


def refuse_principal_fields(data: Any) -> Any:
    """``mode="before"`` validator body shared by the TCP write models.

    Refuses only these two keys: the models keep pydantic's default
    ``extra="ignore"`` for every other unknown key, because Magickit sends
    fields this side does not model and ``extra="forbid"`` would break them
    (msg-027 §3).

    Raises ``ChatroomPrincipalFieldForbiddenError``, deliberately not a
    ``ValueError``: pydantic would wrap a ``ValueError`` into the generic
    ``ValidationError`` envelope, and the caller is owed the specific
    ``error_type``. Any other exception propagates out of validation and
    reaches the registered 422 handler. Pinned by
    ``tests/unit/test_principal_field_forbidden.py::test_tcp_route_answers_422_principal_field_forbidden``.
    """
    if isinstance(data, dict):
        supplied = [key for key in PRINCIPAL_FIELDS if key in data]
        if supplied:
            raise ChatroomPrincipalFieldForbiddenError(
                f"{', '.join(supplied)} cannot be sent on this surface; "
                "only the authenticated (UDS) surface records a principal",
                details={"fields": supplied},
            )
    return data
