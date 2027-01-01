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


@pytest.mark.parametrize("ref", ["", "B/"])
def test_empty_thread_part(ref: str) -> None:
    """Bare or qualified, an empty thread part is malformed (PR #57 gate round 3)."""
    assert parse_thread_ref(ref, default_project="A") is None


def test_split_target() -> None:
    assert split_target("T", origin_project="A") == ("A", "T")
    assert split_target("B/T", origin_project="A") == ("B", "T")


class _FakeResult:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _FakeSession:
    """Answers each lookup with the pairs of its batch that are in ``known``."""

    def __init__(self, known: set[tuple[str, str]]) -> None:
        self.known = known
        self.batch_sizes: list[int] = []

    async def execute(self, stmt):  # type: ignore[no-untyped-def]
        params = stmt.compile().params
        values = next(v for v in params.values() if isinstance(v, list))
        self.batch_sizes.append(len(values))
        return _FakeResult([tuple(v) for v in values if tuple(v) in self.known])


@pytest.mark.asyncio
async def test_existing_thread_pairs_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #57 gate #2: no single lookup carries more than PAIR_LOOKUP_BATCH pairs."""
    from spirrow_conclair.services import integrity

    monkeypatch.setattr(integrity, "PAIR_LOOKUP_BATCH", 3)
    pairs = {("q", f"T-{i}") for i in range(7)}
    known = {("q", "T-0"), ("q", "T-4"), ("q", "T-6")}
    session = _FakeSession(known)
    found = await integrity.existing_thread_pairs(session, pairs)  # type: ignore[arg-type]
    assert found == known
    assert session.batch_sizes == [3, 3, 1]


def test_default_batch_is_below_parameter_limit() -> None:
    from spirrow_conclair.services import integrity

    assert 2 * integrity.PAIR_LOOKUP_BATCH < 32767
