"""Stage-2 open requests: the one parser (spirrow-magickit/T-chatroom-relay-open-thread).

Design: v1 §2 (msg-2307) as kept by v2 (msg-2309). A request is written into
an origin msg's body as

    <!-- mindwire:open-request v1 -->
    ```json
    {"project": "...", "thread_id": "...", "title": "...", "content": "..."}
    ```

and Magickit only displays what ``GET open-requests`` returns, so this module
is the single place that decides what a request is. The approve route
re-parses the stored msg with the same function and compares
``request_sha256`` (v2 Obj-1-4 step 3).

Canonical form, for the sha: the four keys only, ``json.dumps(...,
sort_keys=True, ensure_ascii=False, separators=(",", ":"))``, UTF-8, sha256
hex. Pinned by ``tests/unit/test_open_request.py::test_sha_is_over_the_canonical_form``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from spirrow_conclair.services.relay_open import forbidden_handoff_via

#: The request marker line. Exact, on a line of its own.
OPEN_REQUEST_MARKER = "<!-- mindwire:open-request v1 -->"
#: ``<!-- mindwire:open-request-withdraw <msg-id> -->`` on a line of its own.
WITHDRAW_RE = re.compile(r"<!-- mindwire:open-request-withdraw (msg-[0-9]+) -->", re.ASCII)
_FENCE_OPEN = "```json"
_FENCE_CLOSE = "```"

REQUEST_KEYS: tuple[str, ...] = ("project", "thread_id", "title", "content")
TITLE_MAX = 200
#: Markers a title / content may not carry (case-insensitive), so a request
#: cannot forge the server-built relay headers (M-5).
_MARKER_RE = re.compile(r"mindwire:relay|mindwire:open-request", re.IGNORECASE)

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", re.ASCII)


@dataclass(frozen=True)
class OpenRequest:
    project: str
    thread_id: str
    title: str
    content: str

    def canonical(self) -> str:
        return json.dumps(
            {k: getattr(self, k) for k in REQUEST_KEYS},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ParseResult:
    """``request`` set when the body carries a valid request; ``invalid``
    names why a body that carries the marker is not one. Both ``None``:
    the body carries no marker at all."""

    request: OpenRequest | None = None
    invalid: str | None = None


def _identifier_ok(value: str) -> bool:
    return "\r" not in value and "\n" not in value and _IDENTIFIER_RE.fullmatch(value) is not None


def parse_open_request(content: str, *, origin_project: str) -> ParseResult:
    """Parse the one open request a msg body may carry.

    Pinned case by case by ``tests/unit/test_open_request.py``.
    """
    lines = content.splitlines()
    starts = [i for i, line in enumerate(lines) if line == OPEN_REQUEST_MARKER]
    if not starts:
        return ParseResult()
    if len(starts) > 1:
        return ParseResult(invalid="multiple_requests")
    i = starts[0]
    if i + 1 >= len(lines) or lines[i + 1] != _FENCE_OPEN:
        return ParseResult(invalid="no_json_fence")
    try:
        end = lines.index(_FENCE_CLOSE, i + 2)
    except ValueError:
        return ParseResult(invalid="unclosed_fence")
    try:
        data = json.loads("\n".join(lines[i + 2 : end]))
    except ValueError:
        return ParseResult(invalid="bad_json")
    if not isinstance(data, dict) or sorted(data) != sorted(REQUEST_KEYS):
        return ParseResult(invalid="bad_keys")
    if not all(isinstance(data[k], str) for k in REQUEST_KEYS):
        return ParseResult(invalid="bad_keys")
    for k in REQUEST_KEYS:
        # NUL cannot be stored in a PostgreSQL text column, and a lone
        # surrogate ("\\ud800" in the JSON) cannot be UTF-8 encoded for the
        # digest; either makes the whole request invalid, not the listing.
        if "\x00" in data[k]:
            return ParseResult(invalid="nul_in_text")
        try:
            data[k].encode("utf-8")
        except UnicodeEncodeError:
            return ParseResult(invalid="malformed_unicode")
    req = OpenRequest(**{k: data[k] for k in REQUEST_KEYS})
    if not (_identifier_ok(req.project) and _identifier_ok(req.thread_id)):
        return ParseResult(invalid="identifier_not_representable")
    if req.project == origin_project:
        # Same project is stage 1, not a request (v1 §2).
        return ParseResult(invalid="same_project")
    if (
        not req.title
        or len(req.title) > TITLE_MAX
        or "\r" in req.title
        or "\n" in req.title
        or _MARKER_RE.search(req.title)
    ):
        return ParseResult(invalid="bad_title")
    if not req.content or _MARKER_RE.search(req.content):
        return ParseResult(invalid="bad_content")
    if forbidden_handoff_via(None, req.content) is not None:
        return ParseResult(invalid="forbidden_handoff")
    return ParseResult(request=req)


def withdrawn_msg_ids(content: str) -> set[str]:
    """Request msg-ids this body withdraws (whole-line markers only)."""
    return {
        m.group(1)
        for line in content.splitlines()
        if (m := WITHDRAW_RE.fullmatch(line)) is not None
    }
