"""Application settings (loaded from .env / environment)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: str = Field(
        ...,
        description=(
            "Async SQLAlchemy URL, e.g. "
            "postgresql+asyncpg://conclair_app:***@127.0.0.1:5432/conclair"
        ),
    )
    port: int = 8115
    log_level: str = "INFO"

    # Connection pool sizing for SQLAlchemy async engine.
    db_pool_size: int = 5
    db_max_overflow: int = 10

    # When this deployment started recording close sanctions (see
    # `services.close_sanction`). It is a *deployment* fact -- the instant the
    # recorder went live -- which no constant in the source can know, since
    # code is written before it is shipped. A baked-in date would call every
    # close made between then and the actual rollout corrupt.
    #
    # Left unset, no non-owner close is ever reported as corruption: an
    # unrecorded close cannot be told apart from one written before the
    # recorder existed. That is the safe direction (a missed finding, not a
    # fabricated one) but it does leave the strictest bucket disarmed, so the
    # value is echoed in every `/integrity` response rather than hiding in a
    # config file. Setting it is part of deploying this feature.
    #
    # A naive value is read as UTC.
    sanction_recording_since: datetime | None = None

    # --- UDS principal app (T-conclair-relay-principal-surface v1 §2) ---
    #
    # The one principal allowed to call the relay route, compared by exact
    # string equality. Empty (the default) refuses every relay with
    # ``RelayPrincipalNotAllowed``: fail-closed until a deployment names it.
    # The same principal is refused on the UDS open / post / close routes
    # (``RelayPrincipalScope``), so the relay credential cannot write the
    # references that M-3 d counts as permission.
    relay_principal: str = ""
    # X-6 (T-conclair-cross-project-references-and-relay-target, Obj-9-1):
    # the principals (the human's and Fermi's) whose references on a
    # non-relay msg authorise a relay post, compared by exact string
    # equality. Empty (the default) refuses every relay post with
    # ``RelayTargetNotReferenced``. Read from the environment as a JSON list.
    relay_reference_authorizers: list[str] = Field(default_factory=list)
    # --- relay open (spirrow-magickit/T-chatroom-relay-open-thread v2) ---
    #
    # Rolling-24h limits on stage-1 opens (kind "open"): per origin thread
    # and across the whole server. 0 stops every stage-1 open (fail-closed,
    # v1 §1-6 kept by v2). Stage-2 approvals are not counted: each one is a
    # human click (v2 Obj-1-8).
    relay_open_per_origin_24h: int = Field(default=3, ge=0)
    relay_open_global_24h: int = Field(default=10, ge=0)
    # A stage-2 open request expires this many days after it was posted.
    relay_open_request_ttl_days: int = Field(default=7, ge=1)
    # Path of the UDS socket the principal app binds. Empty refuses to start.
    # Meant to live in a systemd ``RuntimeDirectory`` (mode 0750); the
    # directory's owner / group are checked at deploy time, not here.
    principal_socket_path: str = ""

    # --- session_operator_end (T-conclair-session-operator-end-without-claim-token) ---
    #
    # The one peer uid the principal socket accepts (SO_PEERCRED, checked per
    # connection before any HTTP is read). One int, not a list: v4 Obj-3-2
    # (msg-176). Unset (the default) checks no peer -- the open / post /
    # close / relay routes behave as before (v4 Obj-3-4) -- and operator_end
    # refuses every call with 403 ``OperatorEndNotAllowed``
    # (reason ``peer_uid_unset``).
    # Range: a Linux ``uid_t`` other than ``(uid_t)-1``, which means "no uid".
    principal_peer_uid: int | None = Field(default=None, ge=0, le=2**32 - 2)
    # principal -> hosts whose ``source='loop'`` rows it may close without the
    # claim token. JSON in the environment. Empty (the default) refuses every
    # operator_end call (fail-closed, v1 §2, msg-166). Exact-string matching
    # only; a ``*`` anywhere, an empty host list, an empty host or a malformed
    # principal fails Settings validation at startup:
    # tests/unit/test_operator_end.py::test_grants_refuse_wildcards_and_blanks.
    # Non-empty grants also require the startup check in
    # ``principal_app.check_operator_end_startup``.
    operator_end_grants: dict[str, list[str]] = Field(default_factory=dict)
    # ``<project>/msg-<n>``: the msg that approves the grants above
    # (T-conclair-operator-end-stage2-prereqs v2.2 Obj-3-4 / Obj-3-5). The
    # principal app matches the grants it loaded against it at startup
    # (``services.operator_end_approval``); a mismatch -- or an empty value --
    # leaves operator_end disabled. Anything but empty or that shape fails
    # Settings validation.
    operator_end_approval_msg: str = ""

    # --- identity on chatroom calls (T-identity-required-and-auto-read-cursor) ---
    #
    # ``warn`` is the only value this release accepts: a chatroom call whose
    # identity is missing or not in the registry copy goes through and is
    # counted in ``identity_warnings`` (v2 §2, msg-064). ``enforce`` (422 for a
    # missing identity, 403 for an unknown one, and a startup refusal while the
    # copy has never been synced) is a later PR, proposed only once the
    # conditions in v2 §2 / v3 §1 hold. Until then ``IDENTITY_ENFORCEMENT=enforce``
    # fails Settings validation at startup instead of being silently read as
    # ``warn``: tests/unit/test_identity_registry.py::
    # test_settings_refuse_enforce_until_it_is_implemented.
    identity_enforcement: Literal["warn"] = "warn"

    @field_validator("operator_end_approval_msg")
    @classmethod
    def _approval_ref_shape(cls, value: str) -> str:
        from spirrow_conclair.schemas.operator_end import RULING_RE

        if value and RULING_RE.fullmatch(value) is None:
            raise ValueError("operator_end_approval_msg must be empty or '<project>/msg-<n>'")
        return value

    @field_validator("operator_end_grants")
    @classmethod
    def _grants_are_literal(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        # Imported here: schemas.uds imports exceptions only, but keeping the
        # import local keeps config importable without the schema package.
        from spirrow_conclair.schemas.uds import PRINCIPAL_RE

        for principal, hosts in value.items():
            if "*" in principal or PRINCIPAL_RE.fullmatch(principal) is None:
                raise ValueError("operator_end_grants: a principal is malformed or a wildcard")
            if not hosts:
                raise ValueError("operator_end_grants: a principal has no host")
            for host in hosts:
                if not host or "*" in host or host != host.strip():
                    raise ValueError("operator_end_grants: a host is blank or a wildcard")
        return value


def get_settings() -> Settings:
    return Settings()


SettingsDep = Annotated[Settings, Depends(get_settings)]
