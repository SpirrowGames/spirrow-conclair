"""``next_free_at``: the first slot frees when ``used - limit + 1`` opens left the window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from spirrow_conclair.api.relay_open import WINDOW, next_free_at

T0 = datetime(2026, 12, 24, tzinfo=UTC)
STAMPS = [T0, T0 + timedelta(hours=1), T0 + timedelta(hours=2)]


def test_next_free_at_at_the_limit_is_the_oldest_expiry() -> None:
    assert next_free_at(STAMPS, 3) == STAMPS[0] + WINDOW


def test_next_free_at_after_limit_reduction() -> None:
    # Three opens in the window, limit lowered to one: the oldest expiring
    # still leaves two, so the slot frees only when the newest leaves.
    assert next_free_at(STAMPS, 1) == STAMPS[2] + WINDOW
    assert next_free_at(STAMPS, 2) == STAMPS[1] + WINDOW


def test_next_free_at_zero_limit_never_frees() -> None:
    assert next_free_at(STAMPS, 0) is None
