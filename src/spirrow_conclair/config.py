"""Application settings (loaded from .env / environment)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends
from pydantic import Field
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
    # Path of the UDS socket the principal app binds. Empty refuses to start.
    # Meant to live in a systemd ``RuntimeDirectory`` (mode 0750); the
    # directory's owner / group are checked at deploy time, not here.
    principal_socket_path: str = ""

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


def get_settings() -> Settings:
    return Settings()


SettingsDep = Annotated[Settings, Depends(get_settings)]
