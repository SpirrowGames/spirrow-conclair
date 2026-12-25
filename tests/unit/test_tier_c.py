"""``tier_c``: stored and returned verbatim; Conclair checks only "an object".

Design: spirrow-conclair/T-conclair-message-tier-c-field v2 (msg-339). The
value's content (``v``, labels, limits) is Magickit's to validate (D-3), so
these tests pin that nothing here re-shapes it: no whitespace stripping on
nested strings, no type coercion (``True`` stays ``True``, not ``1``), and
the value reaches the idempotency ``body_hash``. Round trips through the
database are in ``tests/integration/test_api_tier_c.py``.

Comparisons go through ``json.dumps(sort_keys=True)`` rather than ``==``,
because ``True == 1 == 1.0`` in Python and ``==`` would miss a coercion.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB

from spirrow_conclair.models import Message as MessageORM
from spirrow_conclair.schemas import Message, PostMessageRequest
from spirrow_conclair.services.idempotency import build_claim

TIER_C: dict[str, Any] = {
    "v": 1,
    "labels": ["security", "cost"],
    "ask": "  承認しますか？ \n",
    "security_basis": {"mode": "widen", "text": " egress に 1 件追加 "},
}


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _body(**extra: Any) -> dict[str, Any]:
    return {"type": "report", "author": "a", "content": "c", **extra}


def test_omitted_is_none() -> None:
    assert PostMessageRequest.model_validate(_body()).tier_c is None


@pytest.mark.parametrize(
    "value",
    [
        TIER_C,
        {**TIER_C, "v": True},
        {**TIER_C, "v": 1.0},
        {"v": 2, "unknown": {"nested": [None, False, 0]}},
        {},
    ],
    ids=["full", "v-true", "v-float", "unknown-keys", "empty"],
)
def test_value_is_kept_verbatim(value: dict[str, Any]) -> None:
    body = PostMessageRequest.model_validate(_body(tier_c=value))
    assert _canon(body.tier_c) == _canon(value)
    # The read side too: `Message` carries `str_strip_whitespace`, and it
    # must not reach into the stored object either.
    msg = Message.model_validate(
        {
            "project": "p",
            "msg_id": "msg-1",
            "thread_id": "T-1",
            "author": "a",
            "timestamp": "2026-12-25T00:00:00Z",
            "type": "report",
            "content": "c",
            "tier_c": value,
        }
    )
    assert _canon(msg.tier_c) == _canon(value)


@pytest.mark.parametrize("value", [[], "x", 1, True], ids=["array", "string", "number", "bool"])
def test_non_object_is_refused(value: Any) -> None:
    with pytest.raises(ValidationError):
        PostMessageRequest.model_validate(_body(tier_c=value))


def test_body_hash_covers_tier_c() -> None:
    def body_hash(**extra: Any) -> str:
        claim = build_claim(PostMessageRequest.model_validate(_body(idempotency_key="k", **extra)))
        assert claim is not None
        return claim.body_hash

    with_value = body_hash(tier_c=TIER_C)
    assert with_value == body_hash(tier_c=dict(TIER_C))
    assert with_value != body_hash(tier_c={**TIER_C, "labels": ["cost"]})
    # `exclude_unset`: omitted and an explicit null are different requests.
    assert body_hash() != body_hash(tier_c=None)
    assert body_hash() != with_value


def test_orm_column_stores_python_none_as_sql_null() -> None:
    column_type = MessageORM.__table__.c.tier_c.type
    assert isinstance(column_type, JSONB)
    assert column_type.none_as_null is True


#: Two distinct JSON keys that differ only in surrounding whitespace, at the
#: top level and nested (PR #56 gate round 1, Obj-1).
WS_KEYS: dict[str, Any] = {"ask": "first", " ask ": "second", "n": {" k ": 1, "k": 2}}


def test_whitespace_distinct_keys_are_kept() -> None:
    body = PostMessageRequest.model_validate(_body(tier_c=WS_KEYS))
    assert _canon(body.tier_c) == _canon(WS_KEYS)
    msg = Message.model_validate(
        {
            "project": "p",
            "msg_id": "msg-1",
            "thread_id": "T-1",
            "author": "a",
            "timestamp": "2026-12-25T00:00:00Z",
            "type": "report",
            "content": "c",
            "tier_c": WS_KEYS,
        }
    )
    assert _canon(msg.tier_c) == _canon(WS_KEYS)


def test_body_hash_tells_whitespace_distinct_keys_apart() -> None:
    def body_hash(value: dict[str, Any]) -> str:
        claim = build_claim(
            PostMessageRequest.model_validate(_body(idempotency_key="k", tier_c=value))
        )
        assert claim is not None
        return claim.body_hash

    assert body_hash({"ask": "x"}) != body_hash({" ask ": "x"})
