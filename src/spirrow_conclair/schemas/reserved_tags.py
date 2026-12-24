"""Reserved-tag refusal shared by the client-built open and post models.

spirrow-magickit/T-chatroom-relay-open-thread v1 §1-3, kept by v2 (msg-2309):
``relay-opened`` marks threads the relay-open routes create, and only the
server puts it on a row. A client that sends it is refused rather than having
it dropped, for the same reason ``refuse_principal_fields`` refuses: silently
dropping it would let the caller believe the row carries it.

The depth rule does not read this tag -- it reads the server-only
``relay_origin`` column of msg-001 -- so this refusal keeps the tag honest
for readers (the dashboard), not for the depth check.
"""

from __future__ import annotations

from typing import Any

from spirrow_conclair.exceptions import ChatroomReservedTagError

#: The tag the relay-open routes put on the threads they create.
RELAY_OPENED_TAG = "relay-opened"

#: Tags no client-built write may carry. Compared exactly, after the same
#: whitespace strip the models apply to their string fields.
RESERVED_TAGS: frozenset[str] = frozenset({RELAY_OPENED_TAG})


def refuse_reserved_tags(data: Any) -> Any:
    """``mode="before"`` validator body: refuse a reserved value in ``tags``.

    Raises ``ChatroomReservedTagError`` (not ``ValueError``), so the caller
    gets ``error_type = "ReservedTag"`` instead of pydantic's generic
    envelope. Pinned by
    ``tests/unit/test_relay_open_guards.py::test_tcp_open_with_relay_opened_tag_is_422_reserved_tag``
    and ``::test_tcp_post_with_relay_opened_tag_is_422_reserved_tag``.
    """
    if isinstance(data, dict):
        tags = data.get("tags")
        if isinstance(tags, list):
            hit = sorted(
                {t.strip() for t in tags if isinstance(t, str)} & RESERVED_TAGS
            )
            if hit:
                raise ChatroomReservedTagError(
                    f"tag(s) {', '.join(hit)} are set only by the server",
                    details={"tags": hit},
                )
    return data
