"""Pure parts of the identity registry copy and the warn-period counters.

T-identity-required-and-auto-read-cursor v4 §1 (msg-068): the PUT branch
table, the name-set hash, identity classification, the ``via_http`` marker
that keeps the UI's direct handler calls out of the API counters, and the
settings value set of this release.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from spirrow_conclair.api.identities import check_names
from spirrow_conclair.config import Settings
from spirrow_conclair.exceptions import (
    ChatroomDBError,
    ChatroomIdentityNameInvalidError,
    ChatroomRegistryGenerationConflictError,
    ChatroomRegistryMetaMissingError,
    ChatroomStateError,
    ChatroomUnprocessableError,
)
from spirrow_conclair.schemas.identity import BIGINT_MAX, PutIdentitiesRequest
from spirrow_conclair.services.identity import (
    ViaHttp,
    classify_identity,
    decide_registry_put,
    names_sha256,
)

SHA_A = names_sha256(["Bohr", "Fermi"])
SHA_B = names_sha256(["Bohr"])


# --- decide_registry_put -------------------------------------------------


@pytest.mark.parametrize("generation", [1, 2, 10**12])
def test_null_stored_generation_is_always_initial(generation: int) -> None:
    """msg-067 Obj-3-1: NULL is tested first, never compared."""
    assert (
        decide_registry_put(
            stored_generation=None, stored_sha256=None, generation=generation, sha256=SHA_A
        )
        == "initial"
    )


def test_older_generation_is_stale() -> None:
    assert (
        decide_registry_put(stored_generation=5, stored_sha256=SHA_A, generation=4, sha256=SHA_B)
        == "stale"
    )


def test_same_generation_same_names_is_resend() -> None:
    assert (
        decide_registry_put(stored_generation=5, stored_sha256=SHA_A, generation=5, sha256=SHA_A)
        == "resend"
    )


def test_same_generation_other_names_is_conflict() -> None:
    assert (
        decide_registry_put(stored_generation=5, stored_sha256=SHA_A, generation=5, sha256=SHA_B)
        == "conflict"
    )


def test_newer_generation_is_advance() -> None:
    assert (
        decide_registry_put(stored_generation=5, stored_sha256=SHA_A, generation=6, sha256=SHA_A)
        == "advance"
    )


# --- names_sha256 ---------------------------------------------------------


def test_hash_is_of_the_set() -> None:
    assert names_sha256(["Fermi", "Bohr", "Bohr"]) == names_sha256(["Bohr", "Fermi"])
    assert names_sha256(["Bohr"]) != names_sha256(["Bohr", "Fermi"])


def test_hash_is_case_sensitive() -> None:
    assert names_sha256(["bohr"]) != names_sha256(["Bohr"])


# --- request validation ---------------------------------------------------


def test_generation_bound_is_bigint_max() -> None:
    assert BIGINT_MAX == 9223372036854775807
    PutIdentitiesRequest.model_validate({"generation": BIGINT_MAX, "names": ["Bohr"]})
    with pytest.raises(ValidationError):
        PutIdentitiesRequest.model_validate({"generation": BIGINT_MAX + 1, "names": ["Bohr"]})


@pytest.mark.parametrize("generation", [0, -1, "1", 1.5, True, None])
def test_generation_must_be_a_positive_int(generation: object) -> None:
    with pytest.raises(ValidationError):
        PutIdentitiesRequest.model_validate({"generation": generation, "names": ["Bohr"]})


def test_names_must_not_be_empty() -> None:
    with pytest.raises(ValidationError):
        PutIdentitiesRequest.model_validate({"generation": 1, "names": []})


def test_extra_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        PutIdentitiesRequest.model_validate({"generation": 1, "names": ["Bohr"], "x": 1})


def test_check_names_reports_positions() -> None:
    with pytest.raises(ChatroomIdentityNameInvalidError) as ei:
        check_names(["Bohr", "a b", "ok", "x\n", "", "-lead"])
    assert ei.value.details == {"indexes": [1, 3, 4, 5]}
    check_names(["Bohr", "Einstein", "conductor-relay", "a.b_c"])


def test_error_classes_map_to_their_status() -> None:
    assert issubclass(ChatroomRegistryGenerationConflictError, ChatroomStateError)  # 409
    assert issubclass(ChatroomIdentityNameInvalidError, ChatroomUnprocessableError)  # 422
    assert issubclass(ChatroomRegistryMetaMissingError, ChatroomDBError)  # 500
    assert ChatroomRegistryGenerationConflictError("x").error_type == "RegistryGenerationConflict"
    assert ChatroomRegistryMetaMissingError("x").error_type == "RegistryMetaMissing"


# --- classify_identity ---------------------------------------------------


def test_classify_identity() -> None:
    assert classify_identity(None, registered=False) == "missing"
    assert classify_identity("", registered=False) == "missing"
    assert classify_identity("Ghost", registered=False) == "unknown"
    assert classify_identity("Bohr", registered=True) is None


# --- via_http marker ------------------------------------------------------


def test_via_http_is_true_only_through_fastapi() -> None:
    app = FastAPI()

    @app.get("/x")
    async def handler(via_http: ViaHttp = False) -> dict[str, bool]:
        return {"via_http": via_http}

    assert TestClient(app).get("/x").json() == {"via_http": True}
    assert asyncio.run(handler()) == {"via_http": False}


# --- settings -------------------------------------------------------------


def test_settings_default_to_warn() -> None:
    s = Settings(database_url="postgresql+asyncpg://u:p@127.0.0.1:1/x")
    assert s.identity_enforcement == "warn"


def test_settings_refuse_enforce_until_it_is_implemented() -> None:
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+asyncpg://u:p@127.0.0.1:1/x",
            identity_enforcement="enforce",  # type: ignore[arg-type]
        )
