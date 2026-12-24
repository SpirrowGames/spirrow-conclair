"""The stage-2 open-request parser (T-chatroom-relay-open-thread v1 §2 / v2)."""

from __future__ import annotations

import hashlib
import json

import pytest

from spirrow_conclair.services.open_request import (
    OpenRequest,
    parse_open_request,
    withdrawn_msg_ids,
)

_REQ = {"project": "other", "thread_id": "T-new", "title": "A title", "content": "body\n```x```"}


def _body(req: dict[str, object] | str, *, prefix: str = "intro\n") -> str:
    payload = req if isinstance(req, str) else json.dumps(req, ensure_ascii=False)
    return f"{prefix}<!-- mindwire:open-request v1 -->\n```json\n{payload}\n```\nNEXT: Einstein"


def test_valid_request_round_trips_content_verbatim() -> None:
    result = parse_open_request(_body(_REQ), origin_project="here")
    assert result.invalid is None
    assert result.request == OpenRequest(**_REQ)  # type: ignore[arg-type]


def test_no_marker_is_not_a_request() -> None:
    assert parse_open_request("just text", origin_project="here").request is None
    assert parse_open_request("just text", origin_project="here").invalid is None


def test_sha_is_over_the_canonical_form() -> None:
    req = OpenRequest(**_REQ)  # type: ignore[arg-type]
    canonical = json.dumps(_REQ, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert req.canonical() == canonical
    assert req.sha256() == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_body(_REQ) + "\n" + _body(_REQ, prefix=""), "multiple_requests"),
        ("<!-- mindwire:open-request v1 -->\n{}", "no_json_fence"),
        ("<!-- mindwire:open-request v1 -->\n```json\n{}", "unclosed_fence"),
        (_body("{not json"), "bad_json"),
        (_body({**_REQ, "extra": "x"}), "bad_keys"),
        (_body({k: v for k, v in _REQ.items() if k != "title"}), "bad_keys"),
        (_body({**_REQ, "title": 3}), "bad_keys"),
        (_body({**_REQ, "project": "bad project"}), "identifier_not_representable"),
        (_body({**_REQ, "thread_id": "T-x\n"}), "identifier_not_representable"),
        (_body({**_REQ, "project": "here"}), "same_project"),
        (_body({**_REQ, "title": "a\nb"}), "bad_title"),
        (_body({**_REQ, "title": "x" * 201}), "bad_title"),
        (_body({**_REQ, "title": "see mindwire:relay"}), "bad_title"),
        (_body({**_REQ, "content": "<!-- MINDWIRE:RELAY v1 -->"}), "bad_content"),
        (_body({**_REQ, "content": ""}), "bad_content"),
        (_body({**_REQ, "content": "x\nnext: fermi"}), "forbidden_handoff"),
        # ASCII escapes in the stored text: a lone surrogate cannot be
        # UTF-8 encoded for the digest, and NUL cannot be stored.
        (
            _body('{"project":"other","thread_id":"T-new","title":"t","content":"x\\ud800"}'),
            "malformed_unicode",
        ),
        (
            _body('{"project":"other","thread_id":"T-new","title":"t\\u0000","content":"x"}'),
            "nul_in_text",
        ),
        (
            _body('{"project":"other","thread_id":"T-new","title":"t","content":"x\\u0000"}'),
            "nul_in_text",
        ),
    ],
)
def test_invalid_requests(body: str, reason: str) -> None:
    result = parse_open_request(body, origin_project="here")
    assert result.request is None
    assert result.invalid == reason


def test_withdrawn_msg_ids() -> None:
    body = (
        "x\n<!-- mindwire:open-request-withdraw msg-003 -->\n"
        " inline <!-- mindwire:open-request-withdraw msg-004 -->"
    )
    assert withdrawn_msg_ids(body) == {"msg-003"}
