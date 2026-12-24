"""Exception hierarchy for spirrow-conclair.

These map onto HTTP status codes in the FastAPI exception handlers
(see api-design.md §5):

| Exception                    | HTTP code | Notes                              |
|------------------------------|-----------|------------------------------------|
| ChatroomNotFoundError        | 404       | thread / msg / project not found   |
| ChatroomIntegrityError       | 409       | invariant violation                |
| ChatroomSessionConflictError | 409       | agent_sessions write-once refusal  |
| ChatroomPermissionError      | 403       | non-owner action attempted         |
| ChatroomStateError           | 409       | invalid status transition          |
| ChatroomThreadResolvedError  | 409       | write into a resolved thread       |
| ChatroomUnprocessableError   | 422       | request evidence fails a DB check  |
| ChatroomInvalidArgumentError | 422       | blank Summon field (invalid_argument) |
| ChatroomPrincipalFieldForbiddenError | 422 | principal field on the TCP surface |
| ChatroomPrincipalInvalidError | 422     | UDS write without a well-formed principal |
| ChatroomForbiddenHandoffError | 422     | NEXT: Fermi in a relay-opened thread |
| ChatroomReservedTagError     | 422       | client sent the server-only `relay-opened` tag |
| ChatroomRelayUnprocessableError | 422   | relay request refused before any read |
| ChatroomRelayPermissionError | 403      | relay / principal not allowed       |
| ChatroomRelayStateError      | 409      | relay refused by origin/target state |
| ChatroomRelayHeaderError     | 500      | server-built relay header not one line |
| ChatroomSummonStateError     | 409       | summon_conflict / _mismatch / _thread_not_open |
| ChatroomIdempotencyKeyReusedError | 409  | idempotency key reused for a different post |
| ChatroomIdempotencyRequestMismatchError | 422 | idempotency_request disagrees with the body |
| ChatroomIdempotencyUnencodableError | 422 | keyed post / replay-check value not UTF-8 encodable |
| ChatroomRegistryGenerationConflictError | 409 | same registry generation, different names |
| ChatroomIdentityNameInvalidError | 422  | registry name outside IDENTIFIER_RE |
| ChatroomDBError              | 500       | unexpected DB-level failure        |
| ChatroomRegistryMetaMissingError | 500   | registry meta singleton row absent |
| ChatroomOperatorEndPermissionError | 403 | operator_end: OperatorEndNotAllowed |
| ChatroomOperatorEndNotFoundError | 404   | operator_end: operator_end_session_not_found |
| ChatroomOperatorEndStateError | 409      | operator_end: not_loop             |
| ChatroomOperatorEndUnprocessableError | 422 | operator_end: evidence / ruling refused |

Not every class above has its own handler: the set registered in
``register_error_handlers`` (``api/error_handlers.py``) is authoritative.
A subclass with no handler of its own is resolved by Starlette's MRO walk
to its nearest registered ancestor, which is why
``ChatroomThreadResolvedError`` needs no entry in
``register_error_handlers`` to be a 409.
"""

from __future__ import annotations

from typing import Any


class ChatroomError(Exception):
    """Base for all spirrow-conclair domain errors.

    ``error_type`` overrides the envelope's ``error_type`` string, which is
    otherwise the class name (``api/error_handlers._payload``). Only the
    Summon errors set it: their codes (``summon_conflict`` ...) are the wire
    contract Magickit's summon tools were written against.
    """

    error_type: str | None = None

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ChatroomNotFoundError(ChatroomError):
    """Requested resource does not exist."""


class ChatroomIntegrityError(ChatroomError):
    """Invariant violation (FK / unique / format / propose / closes_thread rule)."""


class ChatroomSessionConflictError(ChatroomIntegrityError):
    """A write to ``agent_sessions`` broke the write-once rules (D2' / D7).

    This is a named subclass for the same reason as
    ``ChatroomThreadResolvedError``: ``_payload`` emits
    ``type(exc).__name__``, so the class name is the ``error_type`` on the
    wire, and the MRO walk gives it the parent's 409 without a handler of its
    own. Renaming the class is an API change, and
    ``tests/unit/test_error_handlers.py`` pins the string.

    ``details`` carries exactly ``{"field", "reason"}``, where ``reason`` is
    one of ``immutable`` / ``already_set`` / ``session_id_mismatch``. It never
    carries the stored value, and in particular never ``mindwire_session_id``,
    which the board must not show. The final envelope is fixed in PR 2.
    """

    def __init__(self, message: str, *, field: str, reason: str) -> None:
        super().__init__(message, details={"field": field, "reason": reason})


class ChatroomUnprocessableError(ChatroomError):
    """The request is well-formed but its evidence does not check out.

    A 422, the same status FastAPI gives a body that fails schema
    validation, because to the caller it is the same kind of mistake: the
    payload asserts something that is not so. The difference is only that
    answering needs a DB read, so pydantic cannot do it. Currently raised
    for a ``naysayer_approved`` close sanction whose ``review_msg_id`` is
    not a naysayer msg in the closed thread, and for a
    ``settled_disposition`` close sanction whose ``head_msg_id`` is not the
    closed thread's current head, or not a proposer's ``done``
    (``services.integrity.assert_close_sanction_evidence``).

    Not a ``ChatroomIntegrityError`` subclass on purpose: that would inherit
    its 409 through the MRO walk, and a 409 says "the state of the thread
    forbids this", which is not what happened.
    """


class ChatroomPermissionError(ChatroomError):
    """Caller does not have permission for this action (e.g. non-owner close)."""


class ChatroomStateError(ChatroomError):
    """Operation requested in an incompatible thread/message state."""


class ChatroomThreadResolvedError(ChatroomStateError):
    """A write was refused because the target thread is ``resolved``.

    A named subclass rather than a distinct error, because the thing that has
    to travel is the **name on the wire**. ``_payload`` in
    ``api/error_handlers.py`` emits ``type(exc).__name__``, so raising this
    class -- and nothing else about it -- changes the envelope's
    ``error_type`` from ``"ChatroomStateError"`` to
    ``"ChatroomThreadResolvedError"``.

    Why that string matters, and to whom: spirrow-mindwire classifies
    "the target thread is resolved" at exactly one place
    (``magickit/client.py:_is_thread_resolved_envelope``) so its producers can
    ``except ThreadResolvedError`` instead of matching prose. That classifier
    accepts two forms -- an ``error_type`` that names the state directly, or
    ``ChatroomStateError`` **plus** the literal marker ``status='resolved'``
    in the message text. Before ``assert_thread_writable`` existed, the
    refusal came from ``compute_transition``, whose message renders that
    marker verbatim, so the second form matched. ``assert_thread_writable``
    now answers first on that same call path and its message deliberately
    does not contain the marker (it spells the remedy out in prose instead),
    which silently drops the refusal out of both forms. Naming the state here
    puts it back into the first form -- the one that does not depend on
    anybody's sentence staying worded the way it is today.

    Subclassing is what keeps that free of blast radius. Every existing
    ``except ChatroomStateError`` still catches this, and Starlette resolves
    exception handlers by walking ``type(exc).__mro__``, so the 409 mapping
    registered for the parent still applies with no new handler.

    The wire string is therefore a contract with an out-of-repo consumer, not
    an implementation detail: renaming this class changes an API response.
    ``tests/unit/test_error_handlers.py`` pins the emitted string rather than
    the class, because asserting the class alone would keep passing while the
    envelope drifted -- which is the exact failure this class exists to undo.
    """


class ChatroomInvalidArgumentError(ChatroomUnprocessableError):
    """A Summon request field is empty or whitespace-only (422).

    Envelope: ``error_type = "invalid_argument"``, ``details = {"code":
    "invalid_argument", "fields": [...]}`` -- the same shape Magickit's
    summon tools produce when they refuse a blank field before calling here.
    """

    error_type = "invalid_argument"


class ChatroomPrincipalFieldForbiddenError(ChatroomUnprocessableError):
    """A TCP write carried ``authenticated_principal`` or ``relay_origin`` (422).

    Only the UDS principal app may record a principal, and only the server
    builds ``relay_origin`` (T-conclair-relay-principal-surface v1 §3,
    msg-027). On the TCP surface those keys are refused rather than dropped:
    silently ignoring them would let a caller believe it had authenticated a
    write that is stored with a NULL principal.

    Envelope: ``error_type = "PrincipalFieldForbidden"``, ``details =
    {"fields": [...]}`` -- the forbidden keys the request carried, in a
    fixed order. Pinned by
    ``tests/unit/test_principal_field_forbidden.py``.
    """

    error_type = "PrincipalFieldForbidden"


class ChatroomPrincipalInvalidError(ChatroomUnprocessableError):
    """A UDS write whose ``authenticated_principal`` is missing or malformed.

    Envelope ``error_type = "PrincipalInvalid"``. T-conclair-relay-principal-
    surface v1 §2 (msg-027).
    """

    error_type = "PrincipalInvalid"


class ChatroomForbiddenHandoffError(ChatroomUnprocessableError):
    """A write into a relay-opened thread hands to ``Fermi`` (422).

    spirrow-magickit/T-chatroom-relay-open-thread v2 Obj-1-3 (msg-2309): a
    thread whose msg-001 carries a non-NULL ``relay_origin`` must never hand
    to Fermi, by the structured ``next_participant`` or by a body line.
    Raised by ``services.relay_open.assert_no_forbidden_handoff``.

    Envelope: ``error_type = "ForbiddenHandoff"``, ``details = {"via":
    "next_participant" | "content"}``. Pinned by
    ``tests/unit/test_relay_open_guards.py``.
    """

    error_type = "ForbiddenHandoff"


class ChatroomReservedTagError(ChatroomUnprocessableError):
    """A client-built open or post carried the ``relay-opened`` tag (422).

    The tag is set only by the server on threads the relay-open routes
    create (T-chatroom-relay-open-thread v1 §1-3, kept by v2). Raised by
    ``schemas.reserved_tags.refuse_reserved_tags`` from the request models.

    Envelope: ``error_type = "ReservedTag"``, ``details = {"tags": [...]}``.
    Pinned by ``tests/unit/test_relay_open_guards.py``.
    """

    error_type = "ReservedTag"


class _CodedErrorMixin:
    """``code`` becomes both ``error_type`` and ``details.code``.

    The same shape as ``ChatroomSummonStateError``: the relay codes
    (``RelayStaleHead`` ...) are the wire contract, and the HTTP status comes
    from the parent class through the MRO walk of the registered handlers.
    """

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details={"code": code, **(details or {})})  # type: ignore[call-arg]
        self.error_type = code


class ChatroomRelayUnprocessableError(_CodedErrorMixin, ChatroomUnprocessableError):
    """Relay refused on the request alone (422): ``RelayIdentifierNotRepresentable``,
    ``RelayMarkerInBody``."""


class ChatroomRelayPermissionError(_CodedErrorMixin, ChatroomPermissionError):
    """Relay or principal not allowed (403): ``RelayRoleNotAllowed``,
    ``RelayPrincipalNotAllowed``, ``RelayTargetNotReferenced``,
    ``RelayPrincipalScope``."""


class ChatroomOperatorEndPermissionError(_CodedErrorMixin, ChatroomPermissionError):
    """``session_operator_end`` refused by the server-side authorisation (403).

    ``code`` is always ``OperatorEndNotAllowed``; ``details.reason`` says which
    check refused: ``peer_uid_unset`` / ``grants_empty`` / ``principal`` /
    ``host``. T-conclair-session-operator-end-without-claim-token v1 §2
    (msg-166) as amended by v4 Obj-3-4 (msg-176).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__("OperatorEndNotAllowed", message, details={"reason": reason})


class ChatroomOperatorEndNotFoundError(_CodedErrorMixin, ChatroomNotFoundError):
    """``session_operator_end`` found no row to lock (404).

    ``details = {"code": "operator_end_session_not_found", "cc_session_uuid"}``
    -- an application code, so a deploy-time probe can tell this 404 from an
    unrouted path's ``{"detail": "Not Found"}`` (v5 Obj-4-1, msg-178).
    """

    def __init__(self, uuid: str) -> None:
        super().__init__(
            "operator_end_session_not_found",
            "no agent session with this uuid",
            details={"cc_session_uuid": uuid},
        )


class ChatroomOperatorEndStateError(_CodedErrorMixin, ChatroomStateError):
    """``session_operator_end`` refused by the row's state (409).

    ``not_loop`` (not a ``source='loop'`` row); ``quiescence_unverifiable``
    and ``not_quiescent`` (T-conclair-operator-end-stage2-prereqs), whose
    ``details.signal`` names the check and, for the ``liveness`` and
    ``activity`` signals of ``not_quiescent``, ``details.seconds_since`` how
    long ago the signal was seen (``server_recent_start`` and
    ``server_listener_unconfirmed`` carry none). Never a
    principal, an evidence value or an actor name.
    """


class ChatroomOperatorEndUnprocessableError(_CodedErrorMixin, ChatroomUnprocessableError):
    """``session_operator_end`` evidence or ruling refused (422): ``evidence_missing``,
    ``evidence_mismatch``, ``ruling_not_found``."""


class ChatroomRelayStateError(_CodedErrorMixin, ChatroomStateError):
    """Relay refused by thread state (409): ``RelayOriginTerminal``,
    ``RelayStaleHead``, ``RelayNotYourTurn``, ``RelayDuplicate``."""


class ChatroomSummonStateError(ChatroomStateError):
    """A Summon write refused by the current state (409).

    ``code`` is one of ``summon_conflict`` / ``summon_mismatch`` /
    ``summon_thread_not_open``. It becomes both the envelope's ``error_type``
    and ``details.code``; ``details.active_summon`` carries the mark that is
    currently held (``null`` when none), so a refused caller can see what
    stopped it.
    """

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details={"code": code, **(details or {})})
        self.error_type = code


class ChatroomIdempotencyKeyReusedError(ChatroomIntegrityError):
    """An ``idempotency_key`` already names a different post in this thread (409).

    Envelope ``error_type = "IdempotencyKeyReused"`` -- the wire name the
    Magickit side (T-unit4-turn-request-idempotency, PR-C) classifies on, so
    it is pinned as a string in ``tests/unit/test_error_handlers.py``. Raised
    by the post route when the stored ``request_hash`` or ``body_hash``
    differs from the retry's, and by the replay-check when the stored
    ``request_hash`` differs. ``details`` carries only the key, never the
    stored hashes or msg.
    """

    error_type = "IdempotencyKeyReused"


class ChatroomIdempotencyRequestMismatchError(ChatroomUnprocessableError):
    """``idempotency_request`` does not describe the post it came with (422).

    Envelope ``error_type = "IdempotencyRequestMismatch"``. Raised only on the
    first write of a key (``services.idempotency.check_request_matches_body``):
    a fixed field differs, the content is not a prefix extension, the
    disposition differs outside the owner-fallback rewrite, or the request
    carries a field the contract keeps out of it.
    """

    error_type = "IdempotencyRequestMismatch"


class ChatroomIdempotencyUnencodableError(ChatroomUnprocessableError):
    """A value to be hashed for an idempotency key is not UTF-8 encodable (422).

    Envelope ``error_type = "IdempotencyUnencodable"``. JSON lets a string
    carry an escaped unpaired surrogate (``"\\ud800"``); Python decodes it,
    but it has no UTF-8 encoding, so it cannot be hashed. Raised by
    ``services.idempotency.canonical_hash`` before hashing, on both the keyed
    post route and the replay-check. ``details`` names only the JSON path of
    the offending key or value, never the value.
    """

    error_type = "IdempotencyUnencodable"


class ChatroomRegistryGenerationConflictError(ChatroomStateError):
    """``PUT /v1/identities`` sent the stored generation with other names (409).

    Envelope ``error_type = "RegistryGenerationConflict"`` -- the wire name
    named in T-identity-required-and-auto-read-cursor v3 §1 (msg-066). A
    generation names one list; the sender (Magickit) must bump it for every
    change, so the same generation with a different list is a contract
    violation, not a newer list. ``details`` carries both generations, never
    the names.
    """

    error_type = "RegistryGenerationConflict"


class ChatroomIdentityNameInvalidError(ChatroomUnprocessableError):
    """A registry name does not match ``api.relay.IDENTIFIER_RE`` (422).

    Envelope ``error_type = "IdentityNameInvalid"``. ``details.indexes``
    names the positions of the refused entries, not their values.
    """

    error_type = "IdentityNameInvalid"


class ChatroomDBError(ChatroomError):
    """Unexpected DB-level error (wraps underlying SQLAlchemy / asyncpg failures)."""


class ChatroomRelayHeaderError(_CodedErrorMixin, ChatroomDBError):
    """The server-built relay header is not a single line (500).

    Unreachable while the identifier checks hold; it is the last guard
    before a multi-line header could be stored (msg-027 §4.8).
    """


class ChatroomRegistryMetaMissingError(ChatroomDBError):
    """The registry meta singleton row (``id = 1``) is absent (500).

    Migration 0015 inserts it and nothing deletes it, so its absence is an
    integrity fault. The route reports it rather than recreating the row
    (v3 §1, msg-066).
    """

    error_type = "RegistryMetaMissing"
