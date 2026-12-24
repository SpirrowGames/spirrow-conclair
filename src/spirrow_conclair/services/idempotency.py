"""Keyed chatroom posts: hashing, first-write check, key lookup.

Contract: spirrow-magickit T-unit4-turn-request-idempotency msg-2294 §1, with
the request shape fixed by msg-2326 §3 and the two-route split designed on
spirrow-conclair T-conclair-chatroom-post-idempotency-key (msg-022 / msg-024).
Three separate contracts, each used for one thing only:

1. **First write** (no row for the key yet): when the caller sent an explicit
   ``idempotency_request``, it must describe the post it came with --
   :func:`check_request_matches_body`, else 422 ``IdempotencyRequestMismatch``.
   This is an early-error check; it is *not* what decides whether a retry is
   the same post.
2. **Retry to the post route** (a row exists): ``request_hash`` **and**
   ``body_hash`` must both equal the stored ones -> the stored msg comes back
   with ``replayed: true`` and nothing is written; either differs -> 409
   ``IdempotencyKeyReused``.
3. **Replay-check** (read-only): ``request_hash`` alone -> ``match`` /
   ``absent`` / 409.

Two ways to build the request a key stands for:

(a) ``idempotency_request`` present (Magickit): the object as sent. It is
    hashed as is; it must not carry ``idempotency_key`` / ``timestamp`` /
    ``settled_head_msg_id`` (refused, not stripped).
(b) absent (a direct caller): the body itself, minus ``idempotency_key`` /
    ``idempotency_request`` / ``timestamp`` -- exactly the ``body_hash``
    target, so ``request_hash == body_hash`` and there is nothing to
    cross-check.

Hash normalisation is key order only (``sort_keys``); no rule treats two
different values as equal (null vs "" etc.).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.exceptions import (
    ChatroomIdempotencyRequestMismatchError,
    ChatroomIdempotencyUnencodableError,
)
from spirrow_conclair.models import MessageIdempotencyKey
from spirrow_conclair.schemas.message import Disposition, PostMessageRequest

#: Keys the contract keeps out of ``idempotency_request`` (msg-2292 §2,
#: msg-2326 §3, msg-024 (a)). ``timestamp`` is Conclair's value, not a call
#: argument; ``settled_head_msg_id`` belongs to ``chatroom_close_thread``.
FORBIDDEN_REQUEST_KEYS: tuple[str, ...] = (
    "idempotency_key",
    "timestamp",
    "settled_head_msg_id",
)

#: (key in ``idempotency_request``, name of the actual post's field). The MCP
#: argument is ``msg_type``; the body field is ``type``.
FIXED_FIELDS: tuple[tuple[str, str], ...] = (
    ("author", "author"),
    ("msg_type", "type"),
    ("closes_thread", "closes_thread"),
    ("next_participant", "next_participant"),
)

#: Body fields that are not part of what a key stands for.
#:
#: ``read_advance`` is a side effect on the author's read cursor, not part of
#: the msg. A retry that differs only in it is still the same post: it is
#: replayed, and a replay writes nothing, so the first accepted post's
#: ``read_advance`` is final -- a retry cannot change it in either direction
#: (``auto`` then ``none`` leaves the cursor advanced; ``none`` then ``auto``
#: leaves it where it was). Pinned by ``tests/integration/
#: test_api_read_advance.py::
#: test_keyed_retry_with_other_read_advance_replays_and_keeps_first_effect``.
BODY_HASH_EXCLUDE: frozenset[str] = frozenset(
    {"idempotency_key", "idempotency_request", "timestamp", "read_advance"}
)

_DISPOSITION = TypeAdapter(Disposition)


def _is_unicode_scalar_string(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def assert_utf8_encodable(obj: Any, path: str = "$") -> None:
    """Refuse a string anywhere in ``obj`` (dict keys included) with no UTF-8 form.

    An escaped unpaired surrogate (``"\\ud800"``) is valid JSON and decodes
    to a Python ``str``, but ``str.encode("utf-8")`` raises on it. Raises
    :class:`ChatroomIdempotencyUnencodableError` (422) naming the JSON path
    only. Nested values, list items and keys are all covered: pinned by
    ``tests/unit/test_idempotency.py::test_canonical_hash_refuses_unpaired_surrogate``.
    """
    if isinstance(obj, str):
        if not _is_unicode_scalar_string(obj):
            raise ChatroomIdempotencyUnencodableError(
                "a value to be hashed for the idempotency key contains an "
                "unpaired surrogate and has no UTF-8 encoding",
                details={"path": path},
            )
    elif isinstance(obj, dict):
        for key, value in obj.items():
            key_path = f"{path}.<key>"
            if isinstance(key, str):
                if not _is_unicode_scalar_string(key):
                    raise ChatroomIdempotencyUnencodableError(
                        "a key to be hashed for the idempotency key contains an "
                        "unpaired surrogate and has no UTF-8 encoding",
                        details={"path": key_path},
                    )
                key_path = f"{path}[{json.dumps(key)}]"
            assert_utf8_encodable(value, key_path)
    elif isinstance(obj, (list, tuple)):
        for index, item in enumerate(obj):
            assert_utf8_encodable(item, f"{path}[{index}]")


def canonical_hash(obj: Any) -> str:
    """sha256 hex of ``obj`` as sorted-key compact JSON (UTF-8, no escaping).

    Refuses an unencodable string with a 422 before hashing
    (:func:`assert_utf8_encodable`).
    """
    assert_utf8_encodable(obj)
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def body_hash_target(body: PostMessageRequest) -> dict[str, Any]:
    """What ``body_hash`` is computed over, and (b)'s request.

    ``exclude_unset``: "omitted" and "sent as null" stay distinct.
    """
    return body.model_dump(mode="json", exclude_unset=True, exclude=set(BODY_HASH_EXCLUDE))


@dataclass
class IdempotencyClaim:
    """A keyed post, as handed to ``post_message_in_session``.

    ``explicit_request`` is the (a) request when the caller sent one, else
    ``None`` -- and then the first-write cross-check is skipped. ``replayed``
    is the one output: set to ``True`` when the post was answered from the
    stored row instead of being written.
    """

    key: str
    request_hash: str
    body_hash: str
    explicit_request: dict[str, Any] | None
    replayed: bool = False


def build_claim(body: PostMessageRequest) -> IdempotencyClaim | None:
    """The claim for ``body``, or ``None`` when it carries no key."""
    if body.idempotency_key is None:
        return None
    target = body_hash_target(body)
    body_hash = canonical_hash(target)
    if body.idempotency_request is None:
        return IdempotencyClaim(
            key=body.idempotency_key,
            request_hash=body_hash,
            body_hash=body_hash,
            explicit_request=None,
        )
    return IdempotencyClaim(
        key=body.idempotency_key,
        request_hash=canonical_hash(body.idempotency_request),
        body_hash=body_hash,
        explicit_request=body.idempotency_request,
    )


def _mismatch(reason: str, *, field: str) -> ChatroomIdempotencyRequestMismatchError:
    return ChatroomIdempotencyRequestMismatchError(
        f"idempotency_request does not describe this post: {reason}",
        details={"field": field},
    )


def check_request_matches_body(
    request: dict[str, Any],
    *,
    author: str,
    msg_type: str,
    closes_thread: str | None,
    next_participant: str | None,
    content: str,
    disposition: dict[str, Any] | None,
) -> None:
    """Contract 1: refuse an explicit request that does not describe the post.

    ``disposition`` is the post's disposition in its stored form
    (``model_dump(mode="json", exclude_none=True)``). Raises
    :class:`ChatroomIdempotencyRequestMismatchError` (422) on the first
    failing rule, in this order: forbidden key, fixed field (missing or
    different), content prefix, disposition. Each rule is pinned in
    ``tests/unit/test_idempotency.py``.
    """
    for key in FORBIDDEN_REQUEST_KEYS:
        if key in request:
            raise _mismatch(f"'{key}' is not part of the request", field=key)

    actual = {
        "author": author,
        "type": msg_type,
        "closes_thread": closes_thread,
        "next_participant": next_participant,
    }
    for req_key, body_key in FIXED_FIELDS:
        if req_key not in request:
            raise _mismatch(f"'{req_key}' is missing", field=req_key)
        if request[req_key] != actual[body_key]:
            raise _mismatch(f"'{req_key}' differs from the post's '{body_key}'", field=req_key)

    req_content = request.get("content")
    if not isinstance(req_content, str):
        raise _mismatch("'content' is missing or not a string", field="content")
    if not content.startswith(req_content):
        raise _mismatch("the post's content does not start with the request's", field="content")

    req_disposition = request.get("disposition")
    normalised: dict[str, Any] | None
    if req_disposition is None:
        normalised = None
    else:
        try:
            normalised = _DISPOSITION.validate_python(req_disposition).model_dump(
                mode="json", exclude_none=True
            )
        except ValidationError:
            raise _mismatch(
                "'disposition' is not a valid disposition", field="disposition"
            ) from None
    if normalised == disposition:
        return
    # The one rewrite Magickit may make: replace the caller's disposition by
    # the owner fallback. Shape only, from the stored (schema-validated) form.
    is_owner_fallback = (
        disposition is not None
        and disposition.get("kind") == "blocked_on"
        and disposition.get("fallback") is not None
    )
    if not is_owner_fallback:
        raise _mismatch(
            "'disposition' differs and the post's is not an owner fallback",
            field="disposition",
        )


async def find_key(
    session: AsyncSession, *, project: str, thread_id: str, key: str
) -> MessageIdempotencyKey | None:
    """The stored row for ``key`` in this thread, or ``None``."""
    result = await session.execute(
        select(MessageIdempotencyKey).where(
            MessageIdempotencyKey.project == project,
            MessageIdempotencyKey.thread_id == thread_id,
            MessageIdempotencyKey.idempotency_key == key,
        )
    )
    return result.scalar_one_or_none()
