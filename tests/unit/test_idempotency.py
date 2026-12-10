"""Pure parts of keyed posts (``services.idempotency``).

The DB-backed contracts (replay, 409, replay-check, races) are in
``tests/integration/test_api_idempotency.py``; this file pins the hashing,
the request/body split and the first-write cross-check, which need no DB.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.exceptions import (
    ChatroomIdempotencyKeyReusedError,
    ChatroomIdempotencyRequestMismatchError,
    ChatroomIdempotencyUnencodableError,
    ChatroomIntegrityError,
    ChatroomUnprocessableError,
)
from spirrow_conclair.schemas import (
    PostMessageRequest,
    ReplayCheckAbsentResponse,
    ReplayCheckMatch,
    ReplayCheckMatchResponse,
)
from spirrow_conclair.services import idempotency as svc

# ---------------------------------------------------------------------------
# hash
# ---------------------------------------------------------------------------


def test_hash_ignores_key_order_only() -> None:
    assert svc.canonical_hash({"a": 1, "b": [1, 2]}) == svc.canonical_hash({"b": [1, 2], "a": 1})


def test_hash_does_not_equate_null_and_empty_string() -> None:
    assert svc.canonical_hash({"a": None}) != svc.canonical_hash({"a": ""})


def test_hash_does_not_equate_omitted_and_null() -> None:
    assert svc.canonical_hash({}) != svc.canonical_hash({"a": None})


def test_hash_is_utf8_sha256_of_compact_sorted_json() -> None:
    import hashlib

    expected = hashlib.sha256('{"a":"é","b":1}'.encode()).hexdigest()
    assert svc.canonical_hash({"b": 1, "a": "é"}) == expected


# ---------------------------------------------------------------------------
# build_claim: (a) explicit request vs (b) direct call
# ---------------------------------------------------------------------------


def _body(**overrides: Any) -> PostMessageRequest:
    data: dict[str, Any] = {"type": "report", "author": "alice", "content": "hello"}
    data.update(overrides)
    return PostMessageRequest(**data)


@pytest.mark.parametrize(
    ("obj", "path"),
    [
        ("\ud800", "$"),
        ({"extra": "\ud800"}, '$["extra"]'),
        ({"a": {"b": ["ok", "x\udfff"]}}, '$["a"]["b"][1]'),
        ({"\ud800": "v"}, "$.<key>"),
    ],
)
def test_canonical_hash_refuses_unpaired_surrogate(obj: Any, path: str) -> None:
    with pytest.raises(ChatroomIdempotencyUnencodableError) as exc:
        svc.canonical_hash(obj)
    assert exc.value.details == {"path": path}


def test_canonical_hash_accepts_paired_surrogates_and_non_ascii() -> None:
    svc.canonical_hash({"emoji": "\U0001f600", "jp": "\u3042"})


def test_build_claim_refuses_surrogate_in_request() -> None:
    # FastAPI decodes the body with json.loads and validates the Python
    # object. The `Any` values of `idempotency_request` keep a lone surrogate
    # through that validation, so build_claim must refuse it itself.
    req = PostMessageRequest.model_validate(
        json.loads(
            '{"type":"report","author":"a","content":"hi","idempotency_key":"k",'
            '"idempotency_request":{"extra":"\\ud800"}}'
        )
    )
    with pytest.raises(ChatroomIdempotencyUnencodableError):
        svc.build_claim(req)


def test_typed_str_fields_already_refuse_a_surrogate() -> None:
    # The body's `str` fields (content etc.) never reach the hash with one.
    with pytest.raises(ValidationError):
        PostMessageRequest.model_validate(
            json.loads('{"type":"report","author":"a","content":"\\ud800","idempotency_key":"k"}')
        )


def test_no_key_means_no_claim() -> None:
    assert svc.build_claim(_body()) is None


def test_no_key_ignores_a_stray_request() -> None:
    assert svc.build_claim(_body(idempotency_request={"author": "x"})) is None


def test_direct_call_request_hash_equals_body_hash() -> None:
    claim = svc.build_claim(_body(idempotency_key="k1"))
    assert claim is not None
    assert claim.explicit_request is None
    assert claim.request_hash == claim.body_hash


def test_body_hash_excludes_key_request_and_timestamp() -> None:
    plain = svc.build_claim(_body(idempotency_key="k1"))
    other = svc.build_claim(
        _body(
            idempotency_key="k2",
            timestamp=datetime(2026, 1, 1, tzinfo=UTC),
            idempotency_request={"anything": True},
        )
    )
    assert plain is not None and other is not None
    assert plain.body_hash == other.body_hash
    assert svc.body_hash_target(_body(idempotency_key="k")) == {
        "type": "report",
        "author": "alice",
        "content": "hello",
    }


def test_body_hash_distinguishes_omitted_from_null() -> None:
    a = svc.build_claim(_body(idempotency_key="k"))
    b = svc.build_claim(_body(idempotency_key="k", next_participant=None))
    assert a is not None and b is not None
    assert a.body_hash != b.body_hash


def test_body_hash_changes_with_content() -> None:
    a = svc.build_claim(_body(idempotency_key="k"))
    b = svc.build_claim(_body(idempotency_key="k", content="hello!"))
    assert a is not None and b is not None
    assert a.body_hash != b.body_hash


def test_explicit_request_is_hashed_as_sent() -> None:
    req = {"author": "alice", "msg_type": "report", "content": "hello"}
    claim = svc.build_claim(_body(idempotency_key="k", idempotency_request=req))
    assert claim is not None
    assert claim.explicit_request == req
    assert claim.request_hash == svc.canonical_hash(req)
    assert claim.request_hash != claim.body_hash


# ---------------------------------------------------------------------------
# check_request_matches_body (contract 1)
# ---------------------------------------------------------------------------

_FALLBACK = {
    "kind": "blocked_on",
    "trigger": {"arm": "thread", "ref": "T-x"},
    "wake": "bob",
    "fallback": {"reason": "owner_unresolved", "owner": "carol", "declared": "done"},
}


def _req(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "author": "alice",
        "msg_type": "decide",
        "content": "close it",
        "closes_thread": "T-1",
        "next_participant": None,
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not _DROP}


_DROP = object()


def _check(request: dict[str, Any], **actual: Any) -> None:
    kwargs: dict[str, Any] = {
        "author": "alice",
        "msg_type": "decide",
        "closes_thread": "T-1",
        "next_participant": None,
        "content": "close it",
        "disposition": None,
    }
    kwargs.update(actual)
    svc.check_request_matches_body(request, **kwargs)


def _field_of(exc: pytest.ExceptionInfo[ChatroomIdempotencyRequestMismatchError]) -> str:
    return exc.value.details["field"]


def test_identical_request_passes() -> None:
    _check(_req())


def test_content_with_appended_note_passes() -> None:
    _check(_req(), content="close it\n\n[note]")


@pytest.mark.parametrize("key", list(svc.FORBIDDEN_REQUEST_KEYS))
def test_forbidden_key_in_request_is_refused(key: str) -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(**{key: "x"}))
    assert _field_of(exc) == key


@pytest.mark.parametrize(
    ("req_key", "actual_kw", "other"),
    [
        ("author", "author", "mallory"),
        ("msg_type", "msg_type", "report"),
        ("closes_thread", "closes_thread", None),
        ("next_participant", "next_participant", "bob"),
    ],
)
def test_each_fixed_field_that_differs_is_refused(req_key: str, actual_kw: str, other: Any) -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(), **{actual_kw: other})
    assert _field_of(exc) == req_key


@pytest.mark.parametrize("req_key", [k for k, _ in svc.FIXED_FIELDS])
def test_each_fixed_field_that_is_missing_is_refused(req_key: str) -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(**{req_key: _DROP}))
    assert _field_of(exc) == req_key


def test_request_uses_msg_type_not_type() -> None:
    req = _req(msg_type=_DROP)
    req["type"] = "decide"
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(req)
    assert _field_of(exc) == "msg_type"


def test_content_that_does_not_start_with_the_request_is_refused() -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(), content="[note] close it")
    assert _field_of(exc) == "content"


def test_missing_content_is_refused() -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(content=_DROP))
    assert _field_of(exc) == "content"


def test_same_disposition_passes() -> None:
    _check(_req(disposition={"kind": "done"}), disposition={"kind": "done"})


def test_owner_fallback_rewrite_passes() -> None:
    _check(
        _req(closes_thread=None, msg_type="report", disposition={"kind": "done"}),
        msg_type="report",
        closes_thread=None,
        disposition=_FALLBACK,
    )


def test_other_disposition_change_is_refused() -> None:
    other = {"kind": "blocked_on", "trigger": {"arm": "thread", "ref": "T-x"}, "wake": "bob"}
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(
            _req(closes_thread=None, msg_type="report", disposition={"kind": "done"}),
            msg_type="report",
            closes_thread=None,
            disposition=other,
        )
    assert _field_of(exc) == "disposition"


def test_dropped_disposition_is_refused() -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError):
        _check(_req(disposition={"kind": "done"}), disposition=None)


def test_malformed_request_disposition_is_refused() -> None:
    with pytest.raises(ChatroomIdempotencyRequestMismatchError) as exc:
        _check(_req(disposition={"kind": "nope"}), disposition=None)
    assert _field_of(exc) == "disposition"


# ---------------------------------------------------------------------------
# Wire names (a contract with Magickit PR-C, so pinned as strings)
# ---------------------------------------------------------------------------


@pytest.fixture
def probe() -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/reused")
    def _reused() -> None:
        raise ChatroomIdempotencyKeyReusedError("x", details={"idempotency_key": "k"})

    @app.get("/unencodable")
    def _unencodable() -> None:
        svc.canonical_hash({"extra": "\ud800"})

    @app.get("/mismatch")
    def _mismatch() -> None:
        _check(_req(), author="mallory")

    return TestClient(app, raise_server_exceptions=False)


def test_key_reused_is_409_with_exact_error_type(probe: TestClient) -> None:
    assert issubclass(ChatroomIdempotencyKeyReusedError, ChatroomIntegrityError)
    res = probe.get("/reused")
    assert res.status_code == 409
    assert res.json()["error_type"] == "IdempotencyKeyReused"


def test_request_mismatch_is_422_with_exact_error_type(probe: TestClient) -> None:
    assert issubclass(ChatroomIdempotencyRequestMismatchError, ChatroomUnprocessableError)
    res = probe.get("/mismatch")
    assert res.status_code == 422
    assert res.json()["error_type"] == "IdempotencyRequestMismatch"
    assert res.json()["details"] == {"field": "author"}


def test_unencodable_is_422_with_exact_error_type(probe: TestClient) -> None:
    assert issubclass(ChatroomIdempotencyUnencodableError, ChatroomUnprocessableError)
    res = probe.get("/unencodable")
    assert res.status_code == 422
    assert res.json()["error_type"] == "IdempotencyUnencodable"
    assert res.json()["details"] == {"path": '$["extra"]'}


# ---------------------------------------------------------------------------
# replay-check response shapes
# ---------------------------------------------------------------------------


def test_match_always_carries_all_five_keys_including_nulls() -> None:
    body = ReplayCheckMatchResponse(
        match=ReplayCheckMatch(
            msg_id="msg-002",
            author="alice",
            closes_thread=None,
            owner_override=False,
            close_sanction_kind=None,
        )
    ).model_dump(mode="json")
    assert body == {
        "match": {
            "msg_id": "msg-002",
            "author": "alice",
            "closes_thread": None,
            "owner_override": False,
            "close_sanction_kind": None,
        }
    }


def test_absent_shape() -> None:
    assert ReplayCheckAbsentResponse().model_dump(mode="json") == {"absent": True}


def test_post_response_defaults_to_not_replayed() -> None:
    from spirrow_conclair.schemas import PostMessageResponse

    assert PostMessageResponse.model_fields["replayed"].default is False
