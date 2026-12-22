"""``session_operator_end`` without a database: the evidence contract, the
pre-transaction authorisation, the settings, the request model and the
error envelopes.

T-conclair-session-operator-end-without-claim-token v1 (msg-166) through v6
(msg-180). What needs Postgres -- the lock, the transaction, the audit row,
the race with PUT kind=end -- is in
``tests/integration/test_api_operator_end.py``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from spirrow_conclair.api.error_handlers import register_error_handlers
from spirrow_conclair.config import Settings
from spirrow_conclair.exceptions import (
    ChatroomOperatorEndNotFoundError,
    ChatroomOperatorEndPermissionError,
    ChatroomOperatorEndUnprocessableError,
    ChatroomPrincipalFieldForbiddenError,
    ChatroomPrincipalInvalidError,
)
from spirrow_conclair.models import AgentSession
from spirrow_conclair.principal_app import create_principal_app, decode_ucred_uid
from spirrow_conclair.schemas.operator_end import OperatorEndRequest
from spirrow_conclair.services.operator_end import (
    END_REASON_PREFIX,
    authorize_principal,
    check_evidence,
    check_storable,
    end_reason_for,
)

FIXTURE = Path(__file__).parent.parent / "data" / "operator_end" / "pr_b_dry_run_would_close.json"
DB = "postgresql+asyncpg://u:p@127.0.0.1:1/x"
OPERATOR = "google:operator@example.com"


def _fixture() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return data


def _evidence() -> dict[str, Any]:
    return copy.deepcopy(_fixture()["dry_run_json"])


def _row(**over: Any) -> AgentSession:
    r = _fixture()["row"]
    values = {
        "cc_session_uuid": r["cc_session_uuid"],
        "project": r["project"],
        "host": r["host"],
        "source": r["source"],
        "thread_id": r["thread_id"],
        "identity": r["identity"],
        **over,
    }
    return AgentSession(**values)


UUID: str = _fixture()["row"]["cc_session_uuid"]


def _code(exc: pytest.ExceptionInfo[Any]) -> tuple[str, str]:
    return exc.value.details["code"], exc.value.details.get("field", "")


# --- the evidence contract (v2 Obj-2) ----------------------------------------


def test_real_pr_b_dry_run_output_is_accepted() -> None:
    """The fixture is 8a0505c4's own output, captured unmodified."""
    check_evidence(_evidence(), uuid=UUID, row=_row())


#: Every field the contract requires, as a path into the dry-run JSON.
REQUIRED = [
    ("uuid",),
    ("project",),
    ("dry_run",),
    ("would_close",),
    ("failed",),
    ("state_dir",),
    ("host_premise",),
    ("evidence",),
    *[("evidence", item) for item in ("row_open", "no_process", "no_lease", "run_ended")],
    *[
        ("evidence", item, field)
        for item in ("row_open", "no_process", "no_lease", "run_ended")
        for field in ("holds", "detail")
    ],
    ("evidence", "run_ended", "run_ended"),
    ("evidence", "row_open", "claim_line"),
    *[
        ("evidence", "row_open", "claim_line", field)
        for field in ("uuid", "host", "v2", "verdict", "project", "thread", "identity")
    ],
    ("evidence", "row_open", "row"),
    *[
        ("evidence", "row_open", "row", field)
        for field in ("thread", "identity", "source", "ended_at")
    ],
]


@pytest.mark.parametrize("path", REQUIRED, ids=".".join)
def test_each_missing_field_is_refused(path: tuple[str, ...]) -> None:
    ev = _evidence()
    parent = ev
    for key in path[:-1]:
        parent = parent[key]
    del parent[path[-1]]
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == ("evidence_missing", ".".join(path))


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (False, "evidence_mismatch"),
        ("true", "evidence_missing"),
        (1, "evidence_missing"),
        (None, "evidence_missing"),
    ],
)
def test_would_close_must_be_the_boolean_true(value: Any, code: str) -> None:
    ev = _evidence()
    ev["would_close"] = value
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == (code, "would_close")


@pytest.mark.parametrize("item", ["row_open", "no_process", "no_lease", "run_ended"])
def test_an_item_that_does_not_hold_is_refused(item: str) -> None:
    ev = _evidence()
    ev["evidence"][item]["holds"] = False
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == ("evidence_mismatch", f"evidence.{item}.holds")


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("uuid",), "0f0e0d0c-0000-4000-8000-000000000002"),
        (("project",), "another-project"),
        (("dry_run",), False),
        (("failed",), ["run_ended"]),
        (("evidence", "run_ended", "run_ended"), "unproven"),
        (("evidence", "row_open", "claim_line", "uuid"), "0f0e0d0c-0000-4000-8000-000000000002"),
        (("evidence", "row_open", "claim_line", "host"), "host-b"),
        (("evidence", "row_open", "claim_line", "v2"), False),
        (("evidence", "row_open", "claim_line", "verdict"), "duplicate"),
        # PR #49 gate round 1 item 3: a document contradicting itself.
        (("evidence", "row_open", "claim_line", "project"), "another-project"),
        (("evidence", "row_open", "claim_line", "thread"), "T-other"),
        (("evidence", "row_open", "claim_line", "identity"), "Bohr"),
        (("evidence", "row_open", "row", "thread"), "T-other"),
        (("evidence", "row_open", "row", "identity"), "Bohr"),
        (("evidence", "row_open", "row", "source"), "hook"),
        (("evidence", "row_open", "row", "ended_at"), "2026-12-07T00:00:00Z"),
    ],
    ids=lambda v: ".".join(v) if isinstance(v, tuple) else str(v),
)
def test_evidence_that_names_another_row_or_fails_is_refused(
    path: tuple[str, ...], value: Any
) -> None:
    ev = _evidence()
    parent = ev
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == ("evidence_mismatch", ".".join(path))


def test_evidence_for_another_uuid_than_the_path_is_refused() -> None:
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(_evidence(), uuid="other-uuid", row=_row(cc_session_uuid="other-uuid"))
    assert _code(exc) == ("evidence_mismatch", "uuid")


def test_row_host_must_equal_the_claim_lines_host() -> None:
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(_evidence(), uuid=UUID, row=_row(host="host-b"))
    assert _code(exc) == ("evidence_mismatch", "evidence.row_open.claim_line.host")


def test_empty_host_premise_is_refused() -> None:
    ev = _evidence()
    ev["host_premise"] = ""
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == ("evidence_missing", "host_premise")


def test_refusal_names_the_field_never_a_value() -> None:
    ev = _evidence()
    ev["evidence"]["row_open"]["claim_line"]["host"] = "secret-host-name"
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert "secret-host-name" not in exc.value.message
    assert "host-a" not in exc.value.message
    assert "secret-host-name" not in json.dumps(exc.value.details)


# --- authorisation before the transaction (v1 §2, v4 Obj-3-4) ---------------


def _settings(**over: Any) -> Settings:
    return Settings(database_url=DB, **over)


def test_peer_uid_unset_refuses_even_with_grants() -> None:
    s = _settings(operator_end_grants={OPERATOR: ["host-a"]})
    with pytest.raises(ChatroomOperatorEndPermissionError) as exc:
        authorize_principal(s, s.operator_end_grants, OPERATOR)
    assert exc.value.details == {"code": "OperatorEndNotAllowed", "reason": "peer_uid_unset"}


def test_empty_grants_refuse() -> None:
    with pytest.raises(ChatroomOperatorEndPermissionError) as exc:
        authorize_principal(_settings(principal_peer_uid=1234), {}, OPERATOR)
    assert exc.value.details["reason"] == "grants_empty"


def test_principal_not_in_grants_is_refused() -> None:
    s = _settings(principal_peer_uid=1234, operator_end_grants={OPERATOR: ["host-a"]})
    with pytest.raises(ChatroomOperatorEndPermissionError) as exc:
        authorize_principal(s, s.operator_end_grants, "google:someone-else@example.com")
    assert exc.value.details["reason"] == "principal"
    assert authorize_principal(s, s.operator_end_grants, OPERATOR) == ["host-a"]


def test_grants_match_principal_exactly() -> None:
    s = _settings(principal_peer_uid=1234, operator_end_grants={OPERATOR: ["host-a"]})
    for near in (OPERATOR.upper(), OPERATOR + " ", "google:operator@example.co"):
        with pytest.raises(ChatroomOperatorEndPermissionError):
            authorize_principal(s, s.operator_end_grants, near)


@pytest.mark.parametrize(
    "grants",
    [
        {"*": ["host-a"]},
        {"google:*": ["host-a"]},
        {OPERATOR: ["*"]},
        {OPERATOR: ["host-*"]},
        {OPERATOR: []},
        {OPERATOR: [""]},
        {OPERATOR: [" host-a"]},
        {"operator": ["host-a"]},
    ],
)
def test_grants_refuse_wildcards_and_blanks(grants: dict[str, list[str]]) -> None:
    with pytest.raises(ValidationError):
        _settings(operator_end_grants=grants)


def test_grants_and_peer_uid_default_to_disabled_and_parse_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _settings()
    assert s.operator_end_grants == {} and s.principal_peer_uid is None
    monkeypatch.setenv("OPERATOR_END_GRANTS", json.dumps({OPERATOR: ["host-a", "host-b"]}))
    monkeypatch.setenv("PRINCIPAL_PEER_UID", "1234")
    s = _settings()
    assert s.operator_end_grants == {OPERATOR: ["host-a", "host-b"]}
    assert s.principal_peer_uid == 1234


def test_claim_line_identity_checked_against_a_row_with_null_identity() -> None:
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(_evidence(), uuid=UUID, row=_row(identity=None))
    assert _code(exc) == ("evidence_mismatch", "evidence.row_open.claim_line.identity")


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda ev: ev.__setitem__("extra", "a\x00b"), "evidence.extra"),
        (
            lambda ev: ev["evidence"]["run_ended"]["observed"].__setitem__("note", "\x00"),
            "evidence.evidence.run_ended.observed.note",
        ),
        (
            lambda ev: ev["evidence"]["no_process"].__setitem__("k\x00", 1),
            "evidence.evidence.no_process",
        ),
        (lambda ev: ev.__setitem__("extra", ["ok", "\ud800"]), "evidence.extra[1]"),
        (lambda ev: ev.__setitem__("extra", float("nan")), "evidence.extra"),
        (lambda ev: ev.__setitem__("extra", {"x": float("inf")}), "evidence.extra.x"),
    ],
)
def test_unstorable_evidence_is_refused(mutate: Any, field: str) -> None:
    ev = _evidence()
    mutate(ev)
    with pytest.raises(ChatroomOperatorEndUnprocessableError) as exc:
        check_evidence(ev, uuid=UUID, row=_row())
    assert _code(exc) == ("evidence_unstorable", field)


def test_storable_evidence_passes_the_storage_check() -> None:
    check_storable(_evidence())
    check_storable({"n": 1.5, "s": "\u00e9", "l": [None, True, {"k": "v"}]})


@pytest.mark.parametrize("uid", [0, 1000, 2**31 - 1, 2**31, 2**32 - 2])
def test_ucred_uid_is_unsigned(uid: int) -> None:
    """Linux ``struct ucred`` is ``pid_t`` (signed) then ``uid_t`` /
    ``gid_t`` (unsigned): uid 2**31 must not come back negative."""
    import struct

    assert decode_ucred_uid(struct.pack("iII", 4242, uid, 5)) == uid


@pytest.mark.parametrize("uid", ["-1", str(2**32 - 1), str(2**32)])
def test_peer_uid_outside_the_uid_t_range_is_refused(
    monkeypatch: pytest.MonkeyPatch, uid: str
) -> None:
    monkeypatch.setenv("PRINCIPAL_PEER_UID", uid)
    with pytest.raises(ValidationError):
        _settings()


def test_peer_uid_top_of_range_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRINCIPAL_PEER_UID", str(2**32 - 2))
    assert _settings().principal_peer_uid == 2**32 - 2


def test_peer_uid_is_one_int_not_a_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """v4 Obj-3-2: one uid, refused as a list at the type."""
    monkeypatch.setenv("PRINCIPAL_PEER_UID", "[1234, 5678]")
    with pytest.raises(ValidationError):
        _settings()


# --- end_reason (v2 Obj-5) ----------------------------------------------------


def test_end_reason_names_the_ruling_and_never_the_principal() -> None:
    reason = end_reason_for("spirrow-conclair/msg-170")
    assert reason == END_REASON_PREFIX + "ruling=spirrow-conclair/msg-170"
    assert reason.startswith("operator_recovered (without claim token): ")
    assert "google:" not in reason and "tailnet:" not in reason


# --- the request model --------------------------------------------------------


def _body(**over: Any) -> dict[str, Any]:
    return {
        "authenticated_principal": OPERATOR,
        "claimed_os_user": "sgadmin",
        "ruling": "spirrow-conclair/msg-170",
        "evidence": _evidence(),
        **over,
    }


def test_request_accepts_the_real_dry_run() -> None:
    req = OperatorEndRequest.model_validate(_body())
    assert req.evidence == _evidence()


@pytest.mark.parametrize(
    "ruling",
    [
        "msg-170",
        "spirrow-conclair/170",
        "spirrow-conclair/msg-",
        "a/msg-1\n",
        " a/msg-1",
        "a/b/msg-1",
    ],
)
def test_ruling_shape(ruling: str) -> None:
    with pytest.raises(ValidationError):
        OperatorEndRequest.model_validate(_body(ruling=ruling))


def test_ruling_keeps_zero_padding_verbatim() -> None:
    assert OperatorEndRequest.model_validate(_body(ruling="p/msg-001")).ruling == "p/msg-001"


@pytest.mark.parametrize("user", ["", "a b", "x\n", "-x", "a" * 129])
def test_claimed_os_user_shape(user: str) -> None:
    with pytest.raises(ValidationError):
        OperatorEndRequest.model_validate(_body(claimed_os_user=user))


def test_request_refuses_unknown_keys_relay_origin_and_bad_principal() -> None:
    with pytest.raises(ValidationError):
        OperatorEndRequest.model_validate(_body(extra="x"))
    with pytest.raises(ChatroomPrincipalFieldForbiddenError):
        OperatorEndRequest.model_validate(_body(relay_origin={"kind": "post"}))
    with pytest.raises(ChatroomPrincipalInvalidError):
        OperatorEndRequest.model_validate(_body(authenticated_principal="operator"))
    with pytest.raises(ValidationError):
        OperatorEndRequest.model_validate(_body(evidence=[1]))


# --- envelopes (v5 Obj-4-1) ---------------------------------------------------


def _raising_app(exc: Exception) -> TestClient:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/x")
    async def _x() -> None:
        raise exc

    return TestClient(app)


def test_not_found_envelope_carries_the_application_code() -> None:
    r = _raising_app(ChatroomOperatorEndNotFoundError("u-1")).get("/x")
    assert r.status_code == 404
    assert r.json()["error_type"] == "operator_end_session_not_found"
    assert r.json()["details"] == {
        "code": "operator_end_session_not_found",
        "cc_session_uuid": "u-1",
    }


def test_permission_envelope() -> None:
    r = _raising_app(ChatroomOperatorEndPermissionError("grants_empty", "m")).get("/x")
    assert r.status_code == 403
    assert r.json()["error_type"] == "OperatorEndNotAllowed"
    assert r.json()["details"] == {"code": "OperatorEndNotAllowed", "reason": "grants_empty"}


def test_unrouted_path_404_has_no_application_code() -> None:
    """A deploy probe tells the route's 404 from a missing route's 404."""
    with TestClient(create_principal_app(_settings())) as c:
        r = c.post(f"/v1/agent_sessions/{UUID}/operator_endx", json=_body())
    assert r.status_code == 404
    assert r.json() == {"detail": "Not Found"}
