"""Startup match of ``operator_end_grants`` against the approval record.

T-conclair-operator-end-stage2-prereqs v2.2 Obj-3-4 / Obj-3-5 (msg-209) and
v2.3 Obj-4-2 / Obj-4-3 (msg-211), go msg-212.

The principal app runs ``resolve_effective_grants`` once, at startup, on the
grants *it* loaded. The result -- the *effective* grants -- is the only thing
``operator_end`` authorises against (``services.operator_end.
authorize_principal``); ``Settings.operator_end_grants`` is never read on the
request path. A mismatch leaves the effective grants empty, so every
operator_end call is refused, and the service still starts.

The match (``match_approval``, pure), in order; the first failure decides:

1. grants empty -> disabled, ``grants empty``.
2. ``OPERATOR_END_OWNER_ANCHOR`` is unset, its msg is missing, or its
   ``authenticated_principal`` is NULL or not ``google:`` -> ``anchor``.
3. ``operator_end_approval_msg`` unset or its msg missing -> ``missing``.
4. the approval msg's ``authenticated_principal`` differs from the anchor's
   -> ``anchor``: the approval was not posted by the owner the anchor names.
5. the grants are not exactly one principal equal to the approval's
   ``authenticated_principal`` -> ``principal``.
6. the approval body does not carry exactly one ``APPROVED-HOSTS:`` line, or
   its host set differs from the grants' host set -> ``hosts``.

The anchor is a code constant, not a setting: changing it takes a PR and a
review (v2.3 Obj-4-2).

**The anchor is unset in this release.** v2.3 Obj-4-2 named spirrow-magickit
msg-3268 and made it conditional on that msg carrying a non-NULL ``google:``
principal; read 2026-12-22 through the read-only chatroom tool, its
``authenticated_principal`` is a ``tailnet:`` principal. So the cut of
Obj-4-2 applies: no anchor, step 2 always fails, the effective grants are
always empty, and choosing another anchor goes back to the design thread.

Log lines carry no principal and no host (v2.1 Obj-2-9).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from spirrow_conclair.config import Settings
from spirrow_conclair.models import Message
from spirrow_conclair.schemas.operator_end import RULING_RE

logger = logging.getLogger(__name__)

#: ``(project, msg_id)`` of a msg whose ``authenticated_principal`` is the
#: owner's own. ``None``: no anchor is established (see the module docstring),
#: so operator_end stays disabled whatever the settings say.
OPERATOR_END_OWNER_ANCHOR: tuple[str, str] | None = None

APPROVED_HOSTS_PREFIX = "APPROVED-HOSTS:"
_APPROVED_HOSTS_LINE = re.compile(rf"^{re.escape(APPROVED_HOSTS_PREFIX)}(.*)$", re.MULTILINE)

#: The reasons a match can fail, as they appear in the log line.
#: ``lookup_failed``: reading the anchor or the approval msg raised (the
#: service still starts, with operator_end disabled).
MISMATCH_REASONS = ("anchor", "missing", "principal", "hosts", "lookup_failed")


@dataclass(frozen=True)
class ApprovalRecord:
    """The two fields of a msg the match reads."""

    msg_id: str
    authenticated_principal: str | None
    content: str


@dataclass(frozen=True)
class ApprovalVerdict:
    enabled: bool
    #: ``matched`` / ``grants_empty`` / one of ``MISMATCH_REASONS``.
    reason: str
    approval_msg_id: str | None = None
    effective_grants: dict[str, list[str]] = field(default_factory=dict)

    def log_line(self) -> str:
        if self.enabled:
            return f"operator_end enabled (approval {self.approval_msg_id} matched)"
        if self.reason == "grants_empty":
            return "operator_end disabled (grants empty)"
        return f"operator_end disabled (approval mismatch: {self.reason})"


def _is_google(principal: str | None) -> bool:
    return principal is not None and principal.startswith("google:")


def approved_hosts(content: str) -> set[str] | None:
    """The host set of the one ``APPROVED-HOSTS:`` line, or ``None`` when the
    line is absent, appears more than once, or names no host / a blank host."""
    lines = _APPROVED_HOSTS_LINE.findall(content)
    if len(lines) != 1:
        return None
    hosts = [h.strip() for h in lines[0].split(",")]
    if not hosts or any(not h for h in hosts):
        return None
    return set(hosts)


def match_approval(
    grants: Mapping[str, list[str]],
    *,
    anchor: ApprovalRecord | None,
    approval: ApprovalRecord | None,
) -> ApprovalVerdict:
    """Steps 1-6 of the module docstring. Pure."""
    if not grants:
        return ApprovalVerdict(False, "grants_empty")
    if anchor is None or not _is_google(anchor.authenticated_principal):
        return ApprovalVerdict(False, "anchor")
    if approval is None:
        return ApprovalVerdict(False, "missing")
    if approval.authenticated_principal != anchor.authenticated_principal:
        return ApprovalVerdict(False, "anchor")
    if list(grants) != [approval.authenticated_principal]:
        return ApprovalVerdict(False, "principal")
    hosts = approved_hosts(approval.content)
    (only,) = grants.values()
    if hosts is None or set(only) != hosts:
        return ApprovalVerdict(False, "hosts")
    return ApprovalVerdict(
        True,
        "matched",
        approval_msg_id=approval.msg_id,
        effective_grants={k: list(v) for k, v in grants.items()},
    )


async def _record(session: AsyncSession, project: str, msg_id: str) -> ApprovalRecord | None:
    found = (
        await session.execute(
            select(Message.msg_id, Message.authenticated_principal, Message.content).where(
                Message.project == project, Message.msg_id == msg_id
            )
        )
    ).first()
    if found is None:
        return None
    return ApprovalRecord(found[0], found[1], found[2])


_DEFAULT_ANCHOR = object()


async def resolve_effective_grants(
    session: AsyncSession,
    settings: Settings,
    *,
    anchor_ref: object = _DEFAULT_ANCHOR,
) -> ApprovalVerdict:
    """Read the anchor and the approval msg from this DB and match.

    ``anchor_ref`` exists for tests (a ``(project, msg_id)`` or ``None``);
    production passes nothing and gets ``OPERATOR_END_OWNER_ANCHOR``. An
    unset, missing or non-``google:`` anchor returns ``anchor`` before the
    approval msg is read; with no anchor nothing is read at all (pinned by
    tests/unit/test_operator_end_quiescence.py::test_unset_anchor_reads_nothing).
    """
    grants = settings.operator_end_grants
    if not grants:
        return ApprovalVerdict(False, "grants_empty")
    ref = OPERATOR_END_OWNER_ANCHOR if anchor_ref is _DEFAULT_ANCHOR else anchor_ref
    if not isinstance(ref, tuple):
        # No anchor: decided without touching the DB (PR #50 gate round 1,
        # finding 3).
        return ApprovalVerdict(False, "anchor")
    anchor = await _record(session, ref[0], ref[1])
    if anchor is None or not _is_google(anchor.authenticated_principal):
        # Decided by the anchor alone; the approval msg is not read.
        return ApprovalVerdict(False, "anchor")
    approval = None
    match = RULING_RE.fullmatch(settings.operator_end_approval_msg)
    if match is not None:
        approval = await _record(session, match.group(1), match.group(2))
    return match_approval(grants, anchor=anchor, approval=approval)


__all__ = [
    "APPROVED_HOSTS_PREFIX",
    "MISMATCH_REASONS",
    "OPERATOR_END_OWNER_ANCHOR",
    "ApprovalRecord",
    "ApprovalVerdict",
    "approved_hosts",
    "match_approval",
    "resolve_effective_grants",
]
