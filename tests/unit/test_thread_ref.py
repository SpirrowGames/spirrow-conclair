"""X-1 / X-3: parsing of ``<project>/<thread-id>`` references and targets."""

import pytest

from spirrow_conclair.api.relay import split_target
from spirrow_conclair.services.integrity import parse_thread_ref


def test_bare_ref_is_same_project() -> None:
    assert parse_thread_ref("T", default_project="A") == ("A", "T")


def test_qualified_ref_splits_at_first_slash() -> None:
    assert parse_thread_ref("B/T", default_project="A") == ("B", "T")
    assert parse_thread_ref("B/T/x", default_project="A") == ("B", "T/x")


def test_pairs_distinguish_projects() -> None:
    """Advisory 3: A/T and B/T differ; bare T equals A/T when the origin is A."""
    a = parse_thread_ref("A/T", default_project="A")
    assert a != parse_thread_ref("B/T", default_project="A")
    assert a == parse_thread_ref("T", default_project="A")


@pytest.mark.parametrize("ref", ["/T", "B/", "-B/T", "B C/T", "B\n/T", "é/T", "a" * 201 + "/T"])
def test_malformed_project_part(ref: str) -> None:
    assert parse_thread_ref(ref, default_project="A") is None


def test_split_target() -> None:
    assert split_target("T", origin_project="A") == ("A", "T")
    assert split_target("B/T", origin_project="A") == ("B", "T")
