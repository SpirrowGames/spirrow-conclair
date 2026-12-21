"""T-conclair-operator-end-stage2-prereqs (design v2 msg-205 as amended
through v2.3 msg-211, go msg-212): the pure parts of the liveness contract,
the quiescence checks that decide before touching the DB, and the startup
match of the grants against the approval record. The DB parts are in
tests/integration/test_api_operator_end.py.
"""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from spirrow_conclair import principal_app
from spirrow_conclair.config import Settings
from spirrow_conclair.exceptions import (
    ChatroomOperatorEndStateError,
    ChatroomSessionConflictError,
)
from spirrow_conclair.models import AgentSession
from spirrow_conclair.schemas.agent_session import DeclareAgentSessionRequest
from spirrow_conclair.services import operator_end as svc
from spirrow_conclair.services import operator_end_approval as approval_svc
from spirrow_conclair.services.agent_session import FIXED_COLUMNS, plan_declare
from spirrow_conclair.services.operator_end_approval import (
    ApprovalRecord,
    approved_hosts,
    match_approval,
)

DB = "postgresql+asyncpg://unused:unused@127.0.0.1:5432/unused"
T0 = datetime(2026, 12, 22, 4, 0, tzinfo=UTC)
OWNER = "google:owner@example.com"
X = "google:x@example.com"

# --- the contract's N ------------------------------------------------------


def test_contract_interval_is_300_and_threshold_is_derived() -> None:
    """The Conclair half of the contract test (v2.1 Obj-2-3): the value this
    side accepts is 300; the Mindwire side pins the value it sends."""
    assert svc.LIVENESS_INTERVAL_S == 300
    assert svc.stale_after(svc.LIVENESS_INTERVAL_S) == timedelta(seconds=900)


def test_is_stale_boundary() -> None:
    """msg-204: only rows *older* than 3N. Exactly 900 s is not stale, so a
    ``>`` changed to ``>=`` fails here (v2.2 Obj-3-6)."""
    n = svc.LIVENESS_INTERVAL_S
    eps = timedelta(microseconds=1)
    assert svc.is_stale(T0 - timedelta(seconds=900), T0, n) is False
    assert svc.is_stale(T0 - timedelta(seconds=900) - eps, T0, n) is True
    assert svc.is_stale(T0 - timedelta(seconds=900) + eps, T0, n) is False


# --- declarations ------------------------------------------------------------

LOOP: dict[str, Any] = {
    "project": "p",
    "source": "loop",
    "identity": "Heisenberg",
    "instance_id": "implementer-1",
    "embodiment": "terminal_coding_agent",
    "host": "h",
    "mindwire_session_id": "mw-1",
    "thread_id": "T-x",
    "liveness_interval_s": 300,
}


def _row(**over: Any) -> AgentSession:
    values: dict[str, Any] = {
        **LOOP,
        "cc_session_uuid": "u-1",
        "transcript_path": None,
        "started_at": T0,
        "last_declared_at": T0,
        "ended_at": None,
        "end_reason": None,
        **over,
    }
    return AgentSession(**values)


def _req(kind: str = "declare", **over: Any) -> DeclareAgentSessionRequest:
    return DeclareAgentSessionRequest(**{**LOOP, "kind": kind, **over})


def test_liveness_interval_is_a_fixed_column() -> None:
    assert "liveness_interval_s" in FIXED_COLUMNS
    with pytest.raises(ChatroomSessionConflictError) as info:
        plan_declare(_row(), _req(liveness_interval_s=60), T0)
    assert info.value.details == {"field": "liveness_interval_s", "reason": "immutable"}


def test_liveness_interval_is_written_on_insert() -> None:
    values = plan_declare(None, _req("start"), T0, uuid="u-1")
    assert values["liveness_interval_s"] == 300


@pytest.mark.parametrize("bad", [0, -1, 32768])
def test_liveness_interval_out_of_range_is_a_422(bad: int) -> None:
    with pytest.raises(ValidationError):
        _req(liveness_interval_s=bad)


def test_declare_on_ended_loop_row_is_already_ended_and_writes_nothing() -> None:
    row = _row(ended_at=T0, end_reason="operator")
    with pytest.raises(ChatroomSessionConflictError) as info:
        plan_declare(row, _req("declare"), T0 + timedelta(minutes=5))
    assert info.value.details == {"field": "ended_at", "reason": "already_ended"}
    assert row.last_declared_at == T0


def test_declare_on_open_loop_row_advances() -> None:
    later = T0 + timedelta(minutes=5)
    assert plan_declare(_row(), _req("declare"), later) == {"last_declared_at": later}


# --- quiescence: the checks that decide before any query --------------------


class _NoDb:
    """A session that fails the test if anything queries it."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the check reached the DB ({name})")


async def _check(row: AgentSession, *, now: datetime, uptime: float = 10_000.0) -> None:
    await svc.check_quiescent(_NoDb(), row, db_now=now, server_uptime_s=uptime)  # type: ignore[arg-type]


@pytest.mark.parametrize("interval", [None, 60, 299, 301])
async def test_row_outside_the_contract_is_unverifiable(interval: int | None) -> None:
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(liveness_interval_s=interval), now=T0 + timedelta(hours=1))
    assert info.value.details == {"code": "quiescence_unverifiable", "signal": "contract"}


async def test_fresh_declaration_is_not_quiescent() -> None:
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(), now=T0 + timedelta(seconds=900))
    assert info.value.details == {
        "code": "not_quiescent",
        "signal": "liveness",
        "seconds_since": 900,
    }


@pytest.mark.parametrize("uptime", [0.0, 899.0, 900.0])
async def test_recent_server_start_is_not_quiescent(uptime: float) -> None:
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(), now=T0 + timedelta(seconds=901), uptime=uptime)
    assert info.value.details == {"code": "not_quiescent", "signal": "server_recent_start"}


async def test_null_identity_is_unverifiable() -> None:
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(identity=None), now=T0 + timedelta(seconds=901))
    assert info.value.details == {"code": "quiescence_unverifiable", "signal": "identity"}


# --- the approximate key (v2.1 Obj-2-4, v2.2 Obj-3-2) -----------------------


def test_unregistered_spelling_variant_counts_as_the_identity() -> None:
    assert svc._actor_is_row_identity("agent-name", "agent_name", {"agent_name"})
    assert svc._actor_is_row_identity("Agent Name", "agent_name", {"agent_name"})
    assert svc._actor_is_row_identity("agent_name", "agent_name", {"agent_name"})


def test_registered_other_identity_is_never_folded() -> None:
    """``a-bc`` and ``ab-c`` share the approximate key; when both are
    registered they are two identities and the actor does not count."""
    assert svc._approx_key("a-bc") == svc._approx_key("ab-c")
    assert not svc._actor_is_row_identity("ab-c", "a-bc", {"a-bc", "ab-c"})
    assert svc._actor_is_row_identity("ab-c", "a-bc", {"a-bc"})


def test_approx_key_is_private() -> None:
    assert "_approx_key" not in svc.__all__


# --- the approval match (v2.2 Obj-3-4 / Obj-3-5, v2.3 Obj-4-2) --------------

ANCHOR = ApprovalRecord("msg-1", OWNER, "ruling")


def _approval(principal: str | None = OWNER, hosts: str = "APPROVED-HOSTS: a,b") -> ApprovalRecord:
    return ApprovalRecord("msg-9", principal, f"approve\n{hosts}\n")


def test_matching_approval_enables_exactly_the_grants() -> None:
    v = match_approval({OWNER: ["a", "b"]}, anchor=ANCHOR, approval=_approval())
    assert v.enabled and v.reason == "matched"
    assert v.effective_grants == {OWNER: ["a", "b"]}
    assert v.log_line() == "operator_end enabled (approval msg-9 matched)"


@pytest.mark.parametrize(
    ("grants", "anchor", "approval", "reason"),
    [
        ({}, ANCHOR, _approval(), "grants_empty"),
        ({OWNER: ["a", "b"]}, None, _approval(), "anchor"),
        ({OWNER: ["a", "b"]}, ApprovalRecord("msg-1", None, ""), _approval(), "anchor"),
        (
            {OWNER: ["a", "b"]},
            ApprovalRecord("msg-1", "tailnet:owner", ""),
            _approval(),
            "anchor",
        ),
        ({OWNER: ["a", "b"]}, ANCHOR, None, "missing"),
        # Another authenticated principal X approving itself, grants set to
        # match X exactly: refused by the anchor (v2.3 Obj-4-2).
        ({X: ["a", "b"]}, ANCHOR, _approval(principal=X), "anchor"),
        ({OWNER: ["a", "b"]}, ANCHOR, _approval(principal=None), "anchor"),
        ({X: ["a", "b"]}, ANCHOR, _approval(), "principal"),
        ({OWNER: ["a", "b"], X: ["a"]}, ANCHOR, _approval(), "principal"),
        # Approved A,B; a host C added afterwards is not approved.
        ({OWNER: ["a", "b", "c"]}, ANCHOR, _approval(), "hosts"),
        ({OWNER: ["a"]}, ANCHOR, _approval(), "hosts"),
        ({OWNER: ["a", "b"]}, ANCHOR, _approval(hosts="no line"), "hosts"),
        (
            {OWNER: ["a", "b"]},
            ANCHOR,
            _approval(hosts="APPROVED-HOSTS: a,b\nAPPROVED-HOSTS: a,b"),
            "hosts",
        ),
    ],
)
def test_mismatch_leaves_no_effective_grants(
    grants: dict[str, list[str]],
    anchor: ApprovalRecord | None,
    approval: ApprovalRecord | None,
    reason: str,
) -> None:
    v = match_approval(grants, anchor=anchor, approval=approval)
    assert not v.enabled
    assert v.reason == reason
    assert v.effective_grants == {}
    line = v.log_line()
    for secret in (OWNER, X, "a,b", "owner@", "x@"):
        assert secret not in line
    if reason == "grants_empty":
        assert line == "operator_end disabled (grants empty)"
    else:
        assert line == f"operator_end disabled (approval mismatch: {reason})"


def test_approved_hosts_parsing() -> None:
    assert approved_hosts("APPROVED-HOSTS: a, b") == {"a", "b"}
    assert approved_hosts("APPROVED-HOSTS:") is None
    assert approved_hosts("APPROVED-HOSTS: a,,b") is None
    assert approved_hosts("  APPROVED-HOSTS: a") is None  # must start the line


def test_anchor_is_unset_in_this_release() -> None:
    """spirrow-magickit msg-3268 carries a ``tailnet:`` principal, so the cut
    of v2.3 Obj-4-2 applies: no anchor, operator_end stays disabled."""
    assert approval_svc.OPERATOR_END_OWNER_ANCHOR is None
    v = match_approval({OWNER: ["a", "b"]}, anchor=None, approval=_approval())
    assert not v.enabled and v.reason == "anchor"


def test_approval_msg_setting_shape() -> None:
    assert Settings(database_url=DB).operator_end_approval_msg == ""
    assert Settings(database_url=DB, operator_end_approval_msg="p/msg-1").operator_end_approval_msg
    for bad in ("msg-1", "p/1", "p/msg-1 ", "*/msg-1"):
        with pytest.raises(ValidationError):
            Settings(database_url=DB, operator_end_approval_msg=bad)


# --- the request path reads the effective grants only (v2.3 Obj-4-3) --------


def _attributes_read(fn: Any) -> set[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def test_request_path_never_reads_settings_grants() -> None:
    for fn in (
        principal_app.uds_operator_end,
        svc.authorize_principal,
        svc.operator_end,
        svc.check_quiescent,
    ):
        assert "operator_end_grants" not in _attributes_read(fn), fn.__name__
    assert "operator_end_effective_grants" in inspect.getsource(principal_app.uds_operator_end)


def test_new_app_has_no_effective_grants_before_the_match() -> None:
    s = Settings(database_url=DB, principal_peer_uid=4242, operator_end_grants={OWNER: ["a"]})
    app = principal_app.create_principal_app(s)
    assert app.state.operator_end_effective_grants == {}


def test_state_error_details_carry_no_names() -> None:
    err = svc._not_quiescent("activity", 12.7)
    assert json.dumps(err.details) == json.dumps(
        {"code": "not_quiescent", "signal": "activity", "seconds_since": 12}
    )
