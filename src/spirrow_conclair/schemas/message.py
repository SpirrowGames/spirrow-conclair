"""Message-related schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from spirrow_conclair.schemas.close_sanction_vocab import CloseSanctionKind
from spirrow_conclair.schemas.disposition_vocab import (
    DispositionArm,
    DispositionFallbackReason,
)
from spirrow_conclair.schemas.principal import refuse_principal_fields
from spirrow_conclair.schemas.reserved_tags import refuse_reserved_tags
from spirrow_conclair.schemas.thread import Thread

MessageType = Literal[
    "propose", "question", "answer", "decide", "report", "handoff", "ack"
]

#: A JSON object Conclair stores and returns without looking inside
#: (``tier_c``). The key type turns ``str_strip_whitespace`` off explicitly:
#: both models that carry this type set it, and pydantic applies it to
#: ``dict`` keys, so ``{"ask": 1, " ask ": 2}`` would collapse to one entry.
#: ``Any`` already keeps the values (and nested objects) untouched. Pinned by
#: ``tests/unit/test_tier_c.py::test_value_is_kept_verbatim[ws-distinct-keys]``.
OpaqueObject = dict[Annotated[str, StringConstraints(strip_whitespace=False)], Any]


class CloseSanction(BaseModel):
    """Why a non-owner close was allowed through, as structure rather than a bit.

    ``owner_override`` says only that *some* bypass applied. Two distinct ones
    ride it -- a human Tier-C force-close and the PR-gate ledger carve-out --
    and the audit could not tell them apart from a genuinely corrupt row, so a
    project's issue count grew by one per merged PR. See
    ``services.close_sanction``.

    Conclair does not check the claim (D-3: no cross-service lookups, same
    boundary as ``role``). It checks only that the claim is *shaped* so a
    reader can check it later: a ledger carve-out without ``merged_head`` is
    not re-derivable, and ``messages`` / ``chatroom_events`` are append-only,
    so a hollow record cannot be repaired afterwards. A caller that omits the
    evidence gets 422 now instead of an unfalsifiable row forever.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    #: Wire vocabulary lives in `schemas/close_sanction_vocab.py` -- the one
    #: place every layer imports its Literal from, so this class carries no
    #: string constants of its own.
    kind: CloseSanctionKind
    #: human_override: the Tier-C reason. Required for that kind.
    reason: str | None = None
    #: pr_gate_ledger evidence, all three required for that kind.
    pr: str | None = None
    merged_head: str | None = None
    approving_review_id: str | None = None
    #: naysayer_approved evidence: the msg carrying the fresh APPROVE the
    #: gate accepted. Required for that kind and refused on every other.
    #: Unlike the ledger fields this one *is* checked at write time -- the
    #: msg lives in Conclair's own table, so the check needs no other
    #: service (``services.integrity.assert_close_sanction_evidence``). Only
    #: the shape is checked here; existence and role need the DB.
    review_msg_id: str | None = None
    #: settled_disposition evidence: the thread's head msg, whose ``done``
    #: disposition the close carries out. Required for that kind and refused
    #: on every other. Checked at write time under the thread's row lock --
    #: it must still *be* the head, which is the compare-and-set that keeps a
    #: reply posted after the settlement from being closed over
    #: (``services.integrity.assert_close_sanction_evidence``). Only the shape
    #: is checked here.
    head_msg_id: str | None = None

    @model_validator(mode="after")
    def _evidence_matches_kind(self) -> CloseSanction:
        """Each kind carries exactly its own evidence, and nothing else.

        Every member of ``CloseSanctionKind`` has a branch of its own. The
        final ``else`` used to be the ``unspecified`` branch, which meant a
        newly added kind fell into it silently and was refused as "carries no
        evidence" -- every close of that kind a 422, with a message naming the
        wrong kind. The ``else`` is now unreachable through the wire (the
        ``Literal`` refuses unknown kinds before this runs) and raises, so a
        kind added to the vocabulary without a branch here fails loudly. The
        unit test ``test_every_kind_has_an_explicit_evidence_branch`` pins it.
        """
        ledger_fields = {
            "pr": self.pr,
            "merged_head": self.merged_head,
            "approving_review_id": self.approving_review_id,
        }
        if self.kind != "naysayer_approved" and self.review_msg_id:
            raise ValueError(
                f"close_sanction kind='{self.kind}' does not carry 'review_msg_id'"
            )
        if self.kind != "settled_disposition" and self.head_msg_id:
            raise ValueError(
                f"close_sanction kind='{self.kind}' does not carry 'head_msg_id'"
            )
        if self.kind == "human_override":
            if not self.reason:
                raise ValueError("close_sanction kind='human_override' requires 'reason'")
            supplied = [name for name, v in ledger_fields.items() if v]
            if supplied:
                raise ValueError(
                    f"close_sanction kind='human_override' does not carry "
                    f"ledger evidence, got {sorted(supplied)}"
                )
        elif self.kind == "pr_gate_ledger":
            missing = [name for name, v in ledger_fields.items() if not v]
            if missing:
                raise ValueError(
                    f"close_sanction kind='pr_gate_ledger' requires {sorted(missing)}"
                )
            if self.reason:
                raise ValueError(
                    "close_sanction kind='pr_gate_ledger' does not carry 'reason'"
                )
        elif self.kind == "naysayer_approved":
            if not self.review_msg_id:
                raise ValueError(
                    "close_sanction kind='naysayer_approved' requires 'review_msg_id'"
                )
            # The prose a human wrote alongside an approved close travels in
            # the sibling `owner_override_reason`, not here: the sanction
            # names the evidence, and the evidence is the review.
            supplied = [name for name, v in ledger_fields.items() if v]
            if self.reason:
                supplied.append("reason")
            if supplied:
                raise ValueError(
                    f"close_sanction kind='naysayer_approved' carries only "
                    f"'review_msg_id', got {sorted(supplied)}"
                )
        elif self.kind == "settled_disposition":
            if not self.head_msg_id:
                raise ValueError(
                    "close_sanction kind='settled_disposition' requires 'head_msg_id'"
                )
            # `review_msg_id` is already refused above for every kind but
            # naysayer_approved; the rest are listed here.
            supplied = [name for name, v in ledger_fields.items() if v]
            if self.reason:
                supplied.append("reason")
            if supplied:
                raise ValueError(
                    f"close_sanction kind='settled_disposition' carries only "
                    f"'head_msg_id', got {sorted(supplied)}"
                )
        elif self.kind == "unspecified":
            # A claim of no claim, so it carries no evidence.
            supplied = [name for name, v in ledger_fields.items() if v]
            if self.reason:
                supplied.append("reason")
            if supplied:
                raise ValueError(
                    f"close_sanction kind='unspecified' carries no evidence, "
                    f"got {sorted(supplied)}"
                )
        else:
            # Unreachable through the wire. `raise`, not `assert`: an
            # `assert` statement disappears under `python -O`.
            raise AssertionError(
                f"close_sanction kind={self.kind!r} has no evidence branch in "
                f"CloseSanction._evidence_matches_kind"
            )
        return self


class _DispositionPart(BaseModel):
    """Common config: strict keys, stripped strings.

    ``extra="forbid"`` is the point of this class. ``PostMessageRequest`` has
    no ``extra`` setting, so pydantic's default (``ignore``) is what silently
    dropped every ``disposition`` Magickit forwarded before this field
    existed. Inside the disposition a misspelled key is refused with a 422
    rather than lost the same way.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class DispositionTrigger(_DispositionPart):
    arm: DispositionArm
    ref: str = Field(min_length=1)


class DispositionFallback(_DispositionPart):
    """Record of a system rewrite of the caller's claim (D-8 (3)).

    Present only when Magickit replaced the caller's disposition: ``declared``
    is what the caller said, ``owner`` is the thread owner that failed to
    resolve, ``reason`` names the rule. Conclair does not verify any of it
    (D-3); it only requires the record to be complete so a reader can.
    """

    reason: DispositionFallbackReason
    owner: str = Field(min_length=1)
    declared: Literal["done"]


class DispositionDone(_DispositionPart):
    kind: Literal["done"]


class DispositionBlockedOn(_DispositionPart):
    kind: Literal["blocked_on"]
    trigger: DispositionTrigger
    #: An identity name, stored verbatim. Whether it resolves is Magickit's
    #: question (registry lookup), not Conclair's.
    wake: str = Field(min_length=1)
    fallback: DispositionFallback | None = None


#: ``{kind: done} | {kind: blocked_on, trigger: {arm, ref}, wake, fallback?}``
#: (magickit DESIGN v6 §2 範囲 1; ``fallback``: T-conclair-persist-disposition-
#: and-d8-readback DESIGN v1 §1).
Disposition = Annotated[
    DispositionDone | DispositionBlockedOn, Field(discriminator="kind")
]


class Message(BaseModel):
    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)

    project: str
    msg_id: str
    thread_id: str
    author: str
    timestamp: datetime
    commit_ref: str | None = None
    type: MessageType
    content: str
    reply_to: str | None = None
    references_threads: list[str] = Field(default_factory=list)
    related_tasks: list[str] = Field(default_factory=list)
    closes_thread: str | None = None
    tags: list[str] = Field(default_factory=list)
    # ADR-2026-05-29-12: self-declared runtime form of the authoring agent.
    embodiment: str | None = None
    # ADR-2026-05-27-09 / msg-002 §2: per-msg role the author was acting under.
    # Conclair persists only; Magickit enforces role × allowed_roles.
    role: str | None = None
    # Who acts next. Persisted verbatim; Magickit validates the name. Null on
    # a msg that closes its thread — closing IS "nobody is next" (invariant 7).
    next_participant: str | None = None
    # How the author left the thread. Persisted verbatim (shape-checked
    # only); null when the caller sent none, which includes every msg
    # written before migration 0010.
    #
    # The read side is deliberately more lenient than the write side. The
    # DB CHECK is only a floor (object + known `kind`), so a writer that
    # bypasses the API can store e.g. `{"kind": "blocked_on"}` with no
    # trigger. Validating such a row strictly here would 500 the whole
    # thread view over one msg. Instead the strict model is tried first
    # (left_to_right) and a row it refuses is returned as the raw stored
    # object: the reader sees exactly what is in the DB, and a read-back
    # comparison against what was sent still detects the mismatch.
    # (PR-gate advisory on #32.)
    disposition: Disposition | dict[str, Any] | None = Field(
        default=None, union_mode="left_to_right"
    )
    # Who authenticated the write; NULL for every TCP write (migration 0013).
    # Additive response fields: compatibility with a client that refuses
    # unknown fields has not been verified (msg-031 Obj-3-2).
    authenticated_principal: str | None = None
    # Server-built provenance of a relayed msg; NULL otherwise.
    relay_origin: dict[str, Any] | None = None
    # The post's structured Tier-C declaration, exactly as stored; null when
    # the caller sent none (every msg before migration 0020, and every msg
    # written by open / close / relay). Additive response field.
    tier_c: OpaqueObject | None = None


class PostMessageRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _refuse_principal_fields(cls, data: Any) -> Any:
        return refuse_principal_fields(data)

    @model_validator(mode="before")
    @classmethod
    def _refuse_reserved_tags(cls, data: Any) -> Any:
        return refuse_reserved_tags(data)

    type: MessageType
    author: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1)
    reply_to: str | None = None
    references_threads: list[str] = Field(default_factory=list)
    related_tasks: list[str] = Field(default_factory=list)
    closes_thread: str | None = None
    tags: list[str] = Field(default_factory=list)
    commit_ref: str | None = None
    timestamp: datetime | None = None
    embodiment: str | None = None  # ADR-2026-05-29-12 self-declared
    # ADR-2026-05-27-09 / msg-002 §2: role the author was acting under for
    # this msg. Conclair persists verbatim; Magickit validates against the
    # Prismind identity record's allowed_roles before forwarding.
    role: str | None = None
    # Who acts next, as a field instead of prose at the end of `content`.
    # Omitted -> nothing recorded, nothing checked (pre-existing behaviour).
    # Supplied -> persisted verbatim; no value is reserved and no name is
    # verified here (that needs the identity record, which is Magickit's). The
    # only rule is structural: a msg setting closes_thread must not also name a
    # successor (invariant 7, services.integrity.assert_next_participant_rule).
    next_participant: str | None = None
    # How the author left the thread (done / blocked_on). Optional: omitted
    # -> NULL, the pre-0010 behaviour. Shape is checked here; whether `wake`
    # names a real identity is Magickit's check (D-3). A msg that closes its
    # thread may carry only `{kind: done}` -- see
    # services.integrity.assert_disposition_close_rule.
    disposition: Disposition | None = None
    # The structured Tier-C declaration (spirrow-mindwire
    # T-tierc-declaration-structured-field v6: ``{v, labels, ask,
    # security_basis}``). Optional: omitted -> NULL, the pre-0020 behaviour.
    # Conclair checks only that it is a JSON object; everything inside it is
    # Magickit's to validate (D-3), so it is passed to the row as received
    # (no model, no ``str_strip_whitespace`` on nested strings). Pinned by
    # ``tests/unit/test_tier_c.py::test_value_is_kept_verbatim`` and
    # ``::test_non_object_is_refused``. Part of a key's ``body_hash``: see
    # ``tests/unit/test_tier_c.py::test_body_hash_covers_tier_c``.
    tier_c: OpaqueObject | None = None
    # ADR-2026-06-04-19 D-5: when true, skip the owner==author check for a
    # closes_thread decide so a Tier-C human can force-close a non-owned
    # thread. Conclair only honors the flag (no identity logic) — Magickit is
    # the sole decision point and sets it iff the author is a human identity.
    # The decision to relax the gate's review requirement is separate (that
    # stays in Magickit); this flag relaxes ownership only.
    owner_override: bool = False
    owner_override_reason: str | None = None
    # Which bypass `owner_override` stands for, so the audit can tell a
    # sanctioned close from a corrupt one. Optional and additive: a caller
    # that sends only the boolean is recorded as kind='unspecified', which
    # keeps its close out of the issue list without claiming to know why it
    # was allowed. See `services.close_sanction`.
    close_sanction: CloseSanction | None = None
    # Optional retry key (T-conclair-chatroom-post-idempotency-key). Omitted
    # -> exactly the pre-existing behaviour. Supplied -> the first post with
    # this key in this thread is written and remembered; a retry carrying the
    # same request and body gets the stored msg back (`replayed: true`), and
    # anything else under the same key is a 409. See `services.idempotency`.
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)
    # The caller's original request (Magickit's `chatroom_post_message`
    # arguments minus `idempotency_key`), when the body is a rewrite of it.
    # Omitted -> the body itself is the request. Ignored without a key.
    idempotency_request: dict[str, Any] | None = None
    # Whether this post moves the author's own read cursor up to the new msg
    # (T-conclair-read-advance-none-and-ranged-mark-read v0.1 A-1). Omitted or
    # "auto" -> the pre-existing behaviour (D-3 of msg-061: the author has
    # read their own msg). "none" -> the cursor is left where it is, so a
    # caller that knows what the author was shown (Magickit's judgment page)
    # can follow up with a ranged mark_read instead of marking read whatever
    # arrived after the page was rendered. Not part of a key's body_hash
    # (services.idempotency.BODY_HASH_EXCLUDE): the value the FIRST accepted
    # post carried is final, and a replay writes nothing, so a retry cannot
    # change it in either direction. Pinned by
    # tests/integration/test_api_read_advance.py::
    # test_keyed_retry_with_other_read_advance_replays_and_keeps_first_effect.
    read_advance: Literal["auto", "none"] = "auto"


class PostMessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    msg: Message
    thread_status_changed_to: str | None = None
    # True when the msg was not written by this call but returned from an
    # earlier post with the same idempotency key.
    replayed: bool = False


class ReplayCheckRequest(BaseModel):
    """Read-only lookup: was a post with this key and request already written?

    A POST only because the request object travels in the body; it writes
    nothing. The hash is computed here, so it has exactly one implementation.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    idempotency_key: str = Field(min_length=1, max_length=200)
    idempotency_request: dict[str, Any]


class ReplayCheckMatch(BaseModel):
    """What a replay's authority check needs, and nothing else (no content).

    All five keys are always present; ``null`` is a value, not an omission.
    ``owner_override`` is what was *recorded* (true only when the override
    actually applied, i.e. the author was not the owner), and
    ``close_sanction_kind`` is null when no sanction was recorded (every
    owner close, every non-close).
    """

    msg_id: str
    author: str
    closes_thread: str | None
    owner_override: bool
    close_sanction_kind: str | None


class ReplayCheckMatchResponse(BaseModel):
    # `extra="forbid"` on both arms keeps the response union from reading one
    # shape as the other.
    model_config = ConfigDict(extra="forbid")

    match: ReplayCheckMatch


class ReplayCheckAbsentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    absent: Literal[True] = True


class CloseThreadRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _refuse_principal_fields(cls, data: Any) -> Any:
        return refuse_principal_fields(data)

    summary_content: str = Field(min_length=1)
    author: str = Field(min_length=1, max_length=200)
    affects_threads: list[str] = Field(default_factory=list)
    related_tasks: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    commit_ref: str | None = None
    timestamp: datetime | None = None
    # ADR-2026-05-29-12 self-declared. close emits an internal decide msg
    # which is in the mandatory set; Magickit enforces, Conclair persists.
    embodiment: str | None = None
    # ADR-2026-05-27-09 / msg-002 §2: role the closer was acting under,
    # stamped onto the internal decide msg. Conclair persists verbatim;
    # Magickit validates role × allowed_roles before forwarding.
    role: str | None = None
    # Accepted only to be refused: this route always sets closes_thread, so
    # invariant 7 leaves NULL as the single legal value. The field exists so a
    # caller who supplies one gets a 409 rather than a silent discard.
    next_participant: str | None = None
    # ADR-2026-06-04-19 D-5: human (Tier-C) force-close of a non-owned thread.
    # See CloseThreadRequest note above — Conclair only honors the flag;
    # Magickit decides (human-only) and supplies the reason for the audit.
    owner_override: bool = False
    owner_override_reason: str | None = None
    # See PostMessageRequest.close_sanction. This is the route the PR-gate
    # ledger carve-out uses, so it is the one that carries `pr_gate_ledger`
    # evidence in practice.
    close_sanction: CloseSanction | None = None


class CloseThreadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    thread: Thread
    decide_msg: Message
