"""T-conclair-operator-end-stage2-prereqs (design v2 msg-205 as amended
through v2.3 msg-211, go msg-212): the pure parts of the liveness contract,
the quiescence checks that decide before touching the DB, and the startup
match of the grants against the approval record. The DB parts are in
tests/integration/test_api_operator_end.py.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import textwrap
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from spirrow_conclair import principal_app
from spirrow_conclair.config import Settings
from spirrow_conclair.exceptions import (
    ChatroomOperatorEndStateError,
    ChatroomSessionConflictError,
)
from spirrow_conclair.models import AgentSession
from spirrow_conclair.schemas.agent_session import DeclareAgentSessionRequest
from spirrow_conclair.services import agent_session as agent_session_svc
from spirrow_conclair.services import listener_start as listener_svc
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


def test_hook_row_cannot_carry_a_liveness_interval() -> None:
    """Only the loop runner is under the contract; 0017's CHECK backs this
    (PR #50 gate round 1, finding 4)."""
    with pytest.raises(ValidationError):
        DeclareAgentSessionRequest(
            kind="start", project="p", source="hook", liveness_interval_s=300
        )
    assert DeclareAgentSessionRequest(kind="start", project="p", source="hook")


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


class _ListenerOnly(_NoDb):
    """Answers the one query step 7c makes (the declaration listener's
    availability record) and fails the test on anything else."""

    def __init__(
        self, started_at: datetime | None, last_seen_at: datetime, observed_at: datetime
    ) -> None:
        self.record = None if started_at is None else (started_at, last_seen_at, "w")
        # The observation clock is its own value, not the heartbeat's time
        # (PR #53 gate round 1 advisory), as in ``_Record``.
        self.now = observed_at

    async def scalar(self, _stmt: Any) -> Any:
        # The DB clock check_quiescent reads after the listener record.
        return self.now

    async def execute(self, _stmt: Any) -> Any:
        record = self.record

        class _Result:
            def first(self) -> Any:
                return record

        return _Result()


async def _check(
    row: AgentSession,
    *,
    now: datetime,
    uptime: float = 10_000.0,
    listener_start: datetime | None = T0 - timedelta(days=1),
    observed_at: datetime | None = None,
) -> None:
    # The decision point (u1's DB time) is ``now``; u2 is the record itself.
    # ``observed_at`` is the DB clock after the locked read (default ``now``).
    session = _ListenerOnly(listener_start, now, now if observed_at is None else observed_at)
    u2 = listener_svc.ListenerAvailability(
        listener_start if listener_start is not None else now, now, "w"
    )
    confirmation = svc.ListenerConfirmation(u2, u2)
    await svc.check_quiescent(  # type: ignore[arg-type]
        session, row, server_uptime_s=uptime, confirmation=confirmation
    )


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


@pytest.mark.parametrize(
    "listener_start",
    [None, T0 + timedelta(seconds=901), T0 + timedelta(seconds=1)],
)
async def test_recent_declaration_listener_start_is_not_quiescent(
    listener_start: datetime | None,
) -> None:
    """Step 7c also covers the declaration listener, another process (PR #50
    gate round 1, finding 2): no record, a window that opened at ``db_now``,
    or one exactly 3N old refuses even with a long uptime. No record at all
    is ``server_listener_unconfirmed`` (design v2.5)."""
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(), now=T0 + timedelta(seconds=901), listener_start=listener_start)
    signal = "server_listener_unconfirmed" if listener_start is None else "server_recent_start"
    assert info.value.details == {"code": "not_quiescent", "signal": signal}


def test_availability_gap_boundary() -> None:
    """Exactly ``AVAILABILITY_GAP_S`` since the last heartbeat is still
    available; one microsecond more is not."""
    gap = timedelta(seconds=listener_svc.AVAILABILITY_GAP_S)
    eps = timedelta(microseconds=1)
    rec = listener_svc.ListenerAvailability(T0 - timedelta(hours=1), T0, "w")
    assert listener_svc.continuously_available_for(rec, T0 + gap) == timedelta(hours=1) + gap
    assert listener_svc.continuously_available_for(rec, T0 + gap + eps) is None
    assert listener_svc.continuously_available_for(None, T0) is None
    # Round 4, finding 1: a beat missed or delayed past 1.5 intervals.
    assert listener_svc.AVAILABILITY_GAP_S == 15


async def test_declaration_listener_older_than_3n_passes_7c() -> None:
    """One microsecond past 3N: 7c passes and the next step (7d) decides."""
    now = T0 + timedelta(seconds=901)
    started = now - timedelta(seconds=900, microseconds=1)
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _check(_row(identity=None), now=now, listener_start=started)
    assert info.value.details == {"code": "quiescence_unverifiable", "signal": "identity"}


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


# --- PR #50 gate round 1 ------------------------------------------------------


async def test_insert_conflict_resamples_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 1: when a concurrent writer wins the INSERT, the declaration is
    decided on a clock read after the row lock, never on the one read before
    the INSERT waited."""
    early, late = T0, T0 + timedelta(seconds=1000)
    clock = iter([early, late])
    existing = _row(last_declared_at=T0 - timedelta(hours=1))
    locks = iter([None, existing])

    async def fake_locked(_session: Any, _uuid: str) -> AgentSession | None:
        return next(locks)

    async def fake_now(_session: Any) -> datetime:
        return next(clock)

    class _LostInsert:
        async def scalar(self, _stmt: Any) -> None:
            return None  # ON CONFLICT DO NOTHING: the other writer won

        async def flush(self) -> None:
            return None

    monkeypatch.setattr(agent_session_svc, "_locked", fake_locked)
    monkeypatch.setattr(agent_session_svc, "db_now", fake_now)
    row = await agent_session_svc.declare(_LostInsert(), "u-1", _req("declare"))  # type: ignore[arg-type]
    assert row.last_declared_at == late


async def test_unset_anchor_reads_nothing() -> None:
    """Finding 3: with no anchor the verdict is ``anchor`` and the DB is not
    touched, approval msg configured or not."""
    s = Settings(
        database_url=DB,
        operator_end_grants={OWNER: ["a"]},
        operator_end_approval_msg="p/msg-9",
    )
    verdict = await approval_svc.resolve_effective_grants(_NoDb(), s)  # type: ignore[arg-type]
    assert (verdict.enabled, verdict.reason, verdict.effective_grants) == (False, "anchor", {})
    verdict = await approval_svc.resolve_effective_grants(_NoDb(), s, anchor_ref=None)  # type: ignore[arg-type]
    assert verdict.reason == "anchor"


@pytest.mark.parametrize("anchor", [None, ApprovalRecord("msg-1", "tailnet:o", "r")])
async def test_failed_anchor_skips_the_approval_read(
    monkeypatch: pytest.MonkeyPatch, anchor: ApprovalRecord | None
) -> None:
    """Finding 3: a missing or non-``google:`` anchor decides before the
    approval msg is read."""
    reads: list[tuple[str, str]] = []

    async def fake_record(_session: Any, project: str, msg_id: str) -> ApprovalRecord | None:
        reads.append((project, msg_id))
        return anchor

    monkeypatch.setattr(approval_svc, "_record", fake_record)
    s = Settings(
        database_url=DB,
        operator_end_grants={OWNER: ["a"]},
        operator_end_approval_msg="p/msg-9",
    )
    verdict = await approval_svc.resolve_effective_grants(
        object(),  # type: ignore[arg-type]
        s,
        anchor_ref=("q", "msg-1"),
    )
    assert verdict.reason == "anchor"
    assert reads == [("q", "msg-1")]


async def test_failed_lookup_disables_and_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 3: a lookup that raises leaves the effective grants empty and
    returns (the app still starts)."""

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    async def boom(_session: Any, _settings: Any) -> Any:
        raise ConnectionError("db down")

    monkeypatch.setattr(principal_app._db, "get_sessionmaker", lambda: _Session)
    monkeypatch.setattr(principal_app, "resolve_effective_grants", boom)
    s = Settings(database_url=DB, principal_peer_uid=4242, operator_end_grants={OWNER: ["a"]})
    app = principal_app.create_principal_app(s)
    app.state.operator_end_effective_grants = {OWNER: ["a"]}  # must be overwritten
    verdict = await principal_app.apply_operator_end_approval(app)
    assert (verdict.enabled, verdict.reason) == (False, "lookup_failed")
    assert app.state.operator_end_effective_grants == {}
    assert verdict.log_line() == "operator_end disabled (approval mismatch: lookup_failed)"


def test_principal_uptime_starts_at_lifespan_startup() -> None:
    """Finding 2: the app's clock is unset until its lifespan starts and is
    set on every startup, so construction time never counts as served time."""
    s = Settings(database_url=DB, principal_peer_uid=4242)
    app = principal_app.create_principal_app(s)
    assert app.state.started_monotonic is None
    before = time.monotonic()
    with TestClient(app):
        first = app.state.started_monotonic
        assert first is not None and first >= before
    with TestClient(app):
        assert app.state.started_monotonic > first


# --- PR #50 gate round 3: the heartbeat in main.lifespan -------------------


def _main(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``spirrow_conclair.main`` builds an app at import time, which reads
    ``DATABASE_URL``."""
    monkeypatch.setenv("DATABASE_URL", DB)
    from spirrow_conclair import main

    return main


def _fake_writes(
    monkeypatch: pytest.MonkeyPatch, fail: set[int], fail_commit: set[int] | None = None
) -> list[str]:
    """Return the *committed* listener writes (``start``/``beat``). Write
    number ``n`` in ``fail`` raises; commit number ``n`` in ``fail_commit``
    raises and its write is lost."""
    main = _main(monkeypatch)
    committed: list[str] = []
    counts = {"write": 0, "commit": 0}

    class _Session:
        def __init__(self) -> None:
            self.pending: list[str] = []

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def commit(self) -> None:
            counts["commit"] += 1
            if counts["commit"] in (fail_commit or set()):
                raise ConnectionError("commit lost")
            committed.extend(self.pending)

    def writer(kind: str) -> Any:
        async def write(session: Any, _listener: str, _writer_id: str) -> None:
            counts["write"] += 1
            if counts["write"] in fail:
                raise ConnectionError("db down")
            session.pending.append(kind)

        return write

    monkeypatch.setattr(main, "get_sessionmaker", lambda: _Session)
    monkeypatch.setattr(main, "record_listener_start", writer("start"))
    monkeypatch.setattr(main, "record_listener_heartbeat", writer("beat"))
    monkeypatch.setattr(main, "HEARTBEAT_INTERVAL_S", 0.02)
    return committed


async def _until(cond: Any) -> None:
    for _ in range(500):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def test_heartbeat_breaks_the_window_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real lifespan beats while serving; a failed beat makes the next
    committed write a new window (``start``), then beats resume; the task
    is gone when the lifespan exits."""
    main = _main(monkeypatch)
    writes = _fake_writes(monkeypatch, fail={3})
    app = main.create_app(Settings(database_url=DB))
    async with main.lifespan(app):
        await _until(lambda: len(writes) >= 6)
        task = app.state.listener_heartbeat
    assert task.done()
    # Write 3 raised, so nothing of it was committed.
    assert writes[:4] == ["start", "beat", "start", "beat"]


async def test_lost_commit_makes_the_recovery_a_committed_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4, finding 3: a heartbeat whose commit fails is not committed,
    and the next committed write is a new window before beats resume."""
    main = _main(monkeypatch)
    writes = _fake_writes(monkeypatch, fail=set(), fail_commit={3})
    app = main.create_app(Settings(database_url=DB))
    async with main.lifespan(app):
        await _until(lambda: len(writes) >= 4)
    assert writes[:4] == ["start", "beat", "start", "beat"]


async def test_failed_declaration_breaks_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 5xx on a declaration request sets the flag the heartbeat consumes."""
    main = _main(monkeypatch)
    writes = _fake_writes(monkeypatch, fail=set())
    app = main.create_app(Settings(database_url=DB))
    async with main.lifespan(app):
        await _until(lambda: len(writes) >= 2)
        app.state.declaration_failed = True
        await _until(lambda: "start" in writes[2:])
        assert app.state.declaration_failed is False
    i = writes.index("start", 2)
    assert writes[i + 1 :] == ["beat"] * len(writes[i + 1 :])


def test_declaration_5xx_sets_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """No DB initialised: the declaration route fails with 500, and the
    middleware marks it; a GET does not."""
    main = _main(monkeypatch)
    app = main.create_app(Settings(database_url=DB))
    client = TestClient(app, raise_server_exceptions=False)
    client.get("/v1/agent_sessions?project=p")
    assert app.state.declaration_failed is False
    r = client.put(
        "/v1/agent_sessions/u-1", json={"kind": "start", "project": "p", "source": "hook"}
    )
    assert r.status_code >= 500
    assert app.state.declaration_failed is True


async def test_pending_failure_never_produces_a_plain_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design v2.4 section 1: a declaration failure pending when a beat is due
    turns that beat into a start, so ``last_seen_at`` never advances over the
    failure inside the old window. Every committed write after the flag is
    set, up to and including the first one, is a start."""
    main = _main(monkeypatch)
    writes = _fake_writes(monkeypatch, fail=set())
    app = main.create_app(Settings(database_url=DB))
    async with main.lifespan(app):
        await _until(lambda: len(writes) >= 2)
        seen = len(writes)
        app.state.declaration_failed = True
        await _until(lambda: len(writes) >= seen + 2)
    # A beat already past its flag read may commit once more (that is the
    # race step 7c's second confirmation absorbs); after it, the first write
    # that read the flag is a start.
    after = writes[seen:]
    assert "start" in after[:2]
    assert after.index("start") <= 1



# --- step 7c confirmation (design v2.5 / v2.6) -----------------------------


class _ClockedListener(_NoDb):
    """A scripted DB for ``confirm_declaration_listener``: each poll returns
    the next record of ``records`` and the DB clock advances by ``tick``."""

    def __init__(self, records: list[Any], start: datetime, tick: float) -> None:
        self.records = list(records)
        self.clock = start
        self.tick = timedelta(seconds=tick)
        self.started = False

    async def scalar(self, _stmt: Any) -> Any:
        if not self.started:
            self.started = True
            return self.clock
        self.clock += self.tick
        return self.clock

    async def execute(self, _stmt: Any) -> Any:
        record = self.records.pop(0) if len(self.records) > 1 else self.records[0]

        class _Result:
            def first(self) -> Any:
                return record

        return _Result()


async def _no_sleep(_s: float) -> None:
    return None


async def _confirm(session: Any) -> Any:
    return await svc.confirm_declaration_listener(session, sleep=_no_sleep, poll_s=0)


async def test_confirmation_waits_for_a_second_update_after_the_request() -> None:
    """The gate's T0-T4 order (msg-229): a plain beat chosen before a
    failure commits after the request (u1, old window); the next beat read
    the flag and opened a new window (u2). The confirmation returns u2's new
    window, so the locked check refuses it as too recent."""
    req = T0 + timedelta(hours=2)
    old = T0
    u1 = (old, req + timedelta(seconds=2), "w")
    u2 = (req + timedelta(seconds=12), req + timedelta(seconds=12), "w")
    session = _ClockedListener([None, u1, u2], req, tick=1.0)
    # The first poll sees nothing new (``None`` stands for the old record).
    session.records[0] = (old, req - timedelta(seconds=5), "w")
    conf = await _confirm(session)
    assert conf.u1.last_seen_at == u1[1]
    assert conf.u2.started_at == u2[0]
    assert conf.decision_at - conf.u2.started_at < svc.stale_after(svc.LIVENESS_INTERVAL_S)


async def test_confirmation_refuses_a_writer_change() -> None:
    req = T0
    u1 = (T0 - timedelta(hours=1), req + timedelta(seconds=1), "a")
    u2 = (T0 - timedelta(hours=1), req + timedelta(seconds=11), "b")
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _confirm(_ClockedListener([u1, u2], req, tick=1.0))
    assert info.value.details["signal"] == "server_listener_unconfirmed"


class _JumpingListener(_ClockedListener):
    """``_ClockedListener`` whose clock advances by ``ticks[i]`` on the i-th
    read after the request, so one poll can resume late."""

    def __init__(self, records: list[Any], start: datetime, ticks: list[float]) -> None:
        super().__init__(records, start, 0.0)
        self.ticks = [timedelta(seconds=t) for t in ticks]
        self.polls = 0

    async def execute(self, stmt: Any) -> Any:
        self.polls += 1
        return await super().execute(stmt)

    async def scalar(self, _stmt: Any) -> Any:
        if not self.started:
            self.started = True
            return self.clock
        self.clock += self.ticks.pop(0) if self.ticks else timedelta(seconds=1)
        return self.clock


async def test_confirmation_refuses_a_late_first_observation() -> None:
    """PR #51 gate round 1, finding 3: the principal stalls 40 s after the
    request; the first poll then finds a heartbeat newer than the request.
    It is past the deadline, so it is refused, not accepted as u1."""
    req = T0
    u1 = (T0 - timedelta(hours=1), req + timedelta(seconds=39), "w")
    # A timely u2 follows, so wrongly accepting u1 would succeed instead of
    # reaching this refusal through a second-stage timeout (round 2 advisory).
    u2 = (T0 - timedelta(hours=1), req + timedelta(seconds=40.5), "w")
    session = _JumpingListener([u1, u2], req, ticks=[40.0, 1.0])
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _confirm(session)
    assert info.value.details["signal"] == "server_listener_unconfirmed"
    assert session.polls == 1, "refused on the first poll, before u2 was read"


async def test_confirmation_refuses_a_late_second_observation() -> None:
    """Finding 3, second stage: u1 is on time, then the poll for u2 resumes
    40 s after u1 and finds a newer heartbeat; it is refused."""
    req = T0
    u1 = (T0 - timedelta(hours=1), req + timedelta(seconds=1), "w")
    u2 = (T0 - timedelta(hours=1), req + timedelta(seconds=40), "w")
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _confirm(_JumpingListener([u1, u2], req, ticks=[2.0, 40.0]))
    assert info.value.details["signal"] == "server_listener_unconfirmed"


async def test_confirmation_accepts_on_time_observations() -> None:
    """The control for the two tests above: same records, no stall."""
    req = T0
    u1 = (T0 - timedelta(hours=1), req + timedelta(seconds=1), "w")
    u2 = (T0 - timedelta(hours=1), req + timedelta(seconds=11), "w")
    conf = await _confirm(_JumpingListener([u1, u2], req, ticks=[2.0, 12.0]))
    assert conf.u2.last_seen_at == u2[1]


async def test_confirmation_times_out_without_a_fresh_update() -> None:
    stale = (T0 - timedelta(hours=1), T0 - timedelta(seconds=1), "w")
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _confirm(_ClockedListener([stale], T0, tick=1.0))
    assert info.value.details["signal"] == "server_listener_unconfirmed"


def _conf(u1_at: datetime, started: datetime) -> Any:
    u1 = listener_svc.ListenerAvailability(started, u1_at, "w")
    u2 = listener_svc.ListenerAvailability(started, u1_at + timedelta(seconds=10), "w")
    return svc.ListenerConfirmation(u1, u2)


class _Record(_NoDb):
    """Answers the locked listener read with ``record`` and the DB clock read
    after it with ``now``, logging the order of the two."""

    def __init__(self, record: Any, now: datetime) -> None:
        self.record = record
        self.now = now
        self.calls: list[str] = []

    async def scalar(self, _stmt: Any) -> Any:
        self.calls.append("clock")
        return self.now

    async def execute(self, _stmt: Any) -> Any:
        self.calls.append("listener")
        record = self.record

        class _Result:
            def first(self) -> Any:
                return record

        return _Result()


async def test_liveness_is_judged_at_u1_not_at_the_locked_check() -> None:
    """Obj-6-1 (msg-231): last declaration 899 s before u1 but 903 s before
    the locked check is refused; the 3N must hold at u1."""
    declared = T0
    u1_at = declared + timedelta(seconds=899)
    conf = _conf(u1_at, T0 - timedelta(days=1))
    session = _Record((conf.u2.started_at, conf.u2.last_seen_at, "w"), declared + timedelta(seconds=903))
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await svc.check_quiescent(  # type: ignore[arg-type]
            session,
            _row(last_declared_at=declared),
            server_uptime_s=10_000.0,
            confirmation=conf,
        )
    assert info.value.details["signal"] == "liveness"


async def test_locked_check_more_than_gap_after_u1_is_refused() -> None:
    """Obj-6-2 (msg-231): the limit runs from u1's DB time to the locked
    check, so a delayed u2 write plus a lock wait cannot stretch it."""
    u1_at = T0 + timedelta(hours=1)
    conf = _conf(u1_at, T0 - timedelta(days=1))
    session = _Record((conf.u2.started_at, conf.u2.last_seen_at, "w"), u1_at + timedelta(seconds=listener_svc.AVAILABILITY_GAP_S + 1))
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await svc.check_quiescent(  # type: ignore[arg-type]
            session,
            _row(last_declared_at=T0 - timedelta(days=1)),
            server_uptime_s=10_000.0,
            confirmation=conf,
        )
    assert info.value.details["signal"] == "server_listener_unconfirmed"


async def test_locked_check_refuses_a_window_changed_since_u2() -> None:
    u1_at = T0 + timedelta(hours=1)
    conf = _conf(u1_at, T0 - timedelta(days=1))
    session = _Record((u1_at + timedelta(seconds=11), u1_at + timedelta(seconds=11), "w"), u1_at + timedelta(seconds=12))
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await svc.check_quiescent(  # type: ignore[arg-type]
            session,
            _row(last_declared_at=T0 - timedelta(days=1)),
            server_uptime_s=10_000.0,
            confirmation=conf,
        )
    assert info.value.details["signal"] == "server_listener_unconfirmed"


# --- PR #52 gate round 1 ------------------------------------------------------


async def test_locked_check_reads_the_clock_after_the_listener_record() -> None:
    """Finding 1: u1 at 0 s and u2 at 10 s; the listener then stops and the
    locked read stalls until 31 s, while the DB still holds u2. The freshness
    checks run on the clock read after that record, so the close is refused."""
    u1_at = T0 + timedelta(hours=1)
    conf = _conf(u1_at, T0 - timedelta(days=1))
    session = _Record(
        (conf.u2.started_at, conf.u2.last_seen_at, "w"), u1_at + timedelta(seconds=31)
    )
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await svc.check_quiescent(  # type: ignore[arg-type]
            session,
            _row(last_declared_at=T0 - timedelta(days=1)),
            server_uptime_s=10_000.0,
            confirmation=conf,
        )
    assert info.value.details["signal"] == "server_listener_unconfirmed"
    assert session.calls == ["listener", "clock"]


async def test_locked_check_judges_the_window_age_on_u2_not_u1() -> None:
    """Finding 2: u1 is in an old window, u2 in a window opened after the
    request (a restart between the two observations), and the locked read
    still returns u2. The window age is taken from u2, so it is refused as a
    recent start; judged on u1's day-old window this step would pass."""
    u1_at = T0 + timedelta(hours=1)
    u1 = listener_svc.ListenerAvailability(T0 - timedelta(days=1), u1_at, "w")
    new_start = u1_at + timedelta(seconds=5)
    u2 = listener_svc.ListenerAvailability(new_start, u1_at + timedelta(seconds=10), "w")
    conf = svc.ListenerConfirmation(u1, u2)
    session = _Record((u2.started_at, u2.last_seen_at, "w"), u1_at + timedelta(seconds=11))
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await svc.check_quiescent(  # type: ignore[arg-type]
            session,
            _row(last_declared_at=T0 - timedelta(days=1)),
            server_uptime_s=10_000.0,
            confirmation=conf,
        )
    assert info.value.details["signal"] == "server_recent_start"
    assert session.calls == ["listener", "clock"]


async def _stale_locked_heartbeat_check(locked_age_s: float) -> None:
    """u1 (the decision point) is 10 s before the observation, inside the
    gap; the locked record keeps u2's window and writer, and its heartbeat is
    ``locked_age_s`` old when the clock is read after it."""
    u1_at = T0 + timedelta(hours=1)
    conf = _conf(u1_at, T0 - timedelta(days=1))
    observed_at = u1_at + timedelta(seconds=10)
    session = _Record(
        (conf.u2.started_at, observed_at - timedelta(seconds=locked_age_s), "w"), observed_at
    )
    await svc.check_quiescent(  # type: ignore[arg-type]
        session,
        _row(last_declared_at=T0 - timedelta(days=1), identity=None),
        server_uptime_s=10_000.0,
        confirmation=conf,
    )


async def test_stale_locked_heartbeat_is_refused_within_the_decision_gap() -> None:
    """PR #53 gate round 2: the decision-to-observation interval (10 s) is
    within ``AVAILABILITY_GAP_S``, so only the locked heartbeat's freshness
    (``continuously_available_for``) can refuse here."""
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _stale_locked_heartbeat_check(listener_svc.AVAILABILITY_GAP_S + 1)
    assert info.value.details["signal"] == "server_listener_unconfirmed"


async def test_fresh_locked_heartbeat_passes_step_7c() -> None:
    """Control for the test above: the same inputs with a heartbeat inside
    the gap pass 7c and stop at 7d (the row has no identity)."""
    with pytest.raises(ChatroomOperatorEndStateError) as info:
        await _stale_locked_heartbeat_check(listener_svc.AVAILABILITY_GAP_S - 1)
    assert info.value.details["signal"] == "identity"
