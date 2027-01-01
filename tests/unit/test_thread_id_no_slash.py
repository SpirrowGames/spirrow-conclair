"""X-2: a new thread id may not contain '/'."""

import pytest
from pydantic import ValidationError

from spirrow_conclair.models.thread import Thread
from spirrow_conclair.schemas.thread import OpenThreadRequest

_BODY = {"title": "t", "owner": "Bohr", "propose_content": "p"}


@pytest.mark.parametrize("thread_id", ["a/b", "/T", "T/", "p/T-x/y"])
def test_open_refuses_slash(thread_id: str) -> None:
    with pytest.raises(ValidationError):
        OpenThreadRequest.model_validate({**_BODY, "thread_id": thread_id})


def test_open_accepts_plain_id() -> None:
    assert OpenThreadRequest.model_validate({**_BODY, "thread_id": "T-x.1_y"}).thread_id == "T-x.1_y"


def test_model_mirrors_migration_check() -> None:
    names = {c.name for c in Thread.__table__.constraints}
    assert "threads_thread_id_no_slash_check" in names
